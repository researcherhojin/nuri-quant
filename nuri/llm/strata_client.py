"""MacBook의 비채점 작업에서 사용하는 로컬 Strata 클라이언트."""

import fcntl
import logging
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import requests

from nuri.core.timezone import kst_now
from nuri.llm import local_client as lc

BASE_URL = "http://127.0.0.1:8081"
MODEL = "qwen3.8-flash-next-unsloth-ud-q4_k_xl"
logger = logging.getLogger(__name__)


def launcher() -> Path:
    return Path(shutil.which("strata") or Path.home() / ".local/bin/strata")


def _health(session: requests.Session) -> dict[str, Any]:
    response = session.get(f"{BASE_URL}/health", timeout=3, allow_redirects=False)
    if response.status_code != 200:
        raise lc.LocalModelError("strata_health", response.status_code)
    health = response.json()
    if not isinstance(health, dict) or health.get("service") != "strata" or health.get("model") != MODEL:
        raise lc.LocalModelError("strata_model_unavailable", MODEL)
    max_context = health.get("max_context")
    if type(max_context) is not int or max_context <= 0 or type(health.get("loaded")) is not bool:
        raise lc.LocalModelError("strata_health", "invalid readiness fields")
    return health


def _ready(session: requests.Session, health: dict[str, Any]) -> dict[str, Any]:
    if not health["loaded"]:
        response = session.post(f"{BASE_URL}/load", json={}, timeout=150, allow_redirects=False)
        if response.status_code != 200:
            raise lc.LocalModelError("strata_load", response.status_code)
        health = _health(session)
    if not health["loaded"]:
        raise lc.LocalModelError("strata_model_unavailable", MODEL)
    return health


@contextmanager
def server() -> Iterator[requests.Session]:
    lock_dir = Path.home() / ".cache/nuri-quant"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "strata.lock").open("a") as lock, requests.Session() as session:
        fcntl.flock(lock, fcntl.LOCK_EX)
        session.trust_env = False
        local_launcher = None
        try:
            try:
                health = _health(session)
            except requests.ConnectionError:
                local_launcher = str(launcher())
                subprocess.run([local_launcher, "start", "quiet"], capture_output=True, timeout=150, check=True)
                health = _health(session)
            _ready(session, health)
            yield session
        finally:
            if local_launcher is not None:
                try:
                    subprocess.run([local_launcher, "stop"], capture_output=True, timeout=100, check=True)
                except (OSError, subprocess.SubprocessError) as exc:
                    logger.warning("Strata 종료 실패 (%s)", type(exc).__name__)


def complete(
    session: requests.Session,
    prompt: str,
    *,
    limit: int,
    temperature: float,
    timeout: float,
    schema: dict[str, Any] | None = None,
    prompt_bound: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    health = _ready(session, _health(session))
    if prompt_bound is not None and prompt_bound + limit > health["max_context"]:
        raise lc.LocalModelError("prompt_too_long", prompt_bound)
    body: dict[str, Any] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": limit,
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "thesis_stage", "schema": schema}}
    response = session.post(f"{BASE_URL}/v1/chat/completions", json=body, timeout=timeout, allow_redirects=False)
    if response.status_code == 502 and schema is not None:
        error = response.json().get("error") or {}
        if error.get("code") == "structured_output_failed":
            return health, body, {"choices": [{"message": {}, "finish_reason": "structured_output_failed"}]}
    response.raise_for_status()
    if response.status_code != 200:
        raise lc.LocalModelError("strata_response", response.status_code)
    return health, body, response.json()


def generate(prompt: str, *, cfg: dict[str, Any], schema: dict[str, Any], session: requests.Session) -> dict[str, Any]:
    options = cfg["options"]
    bound = lc.byte_bound(prompt, cfg)
    if bound + options["num_predict"] > options["num_ctx"]:
        raise lc.LocalModelError("prompt_too_long", bound)
    health, body, response = complete(
        session,
        prompt,
        limit=options["num_predict"],
        temperature=options["temperature"],
        timeout=cfg["timeout_s"],
        schema=schema,
        prompt_bound=bound,
    )
    choice = response["choices"][0]
    usage = response.get("usage") or {}
    text = choice["message"].get("content") or ""
    finish = choice.get("finish_reason")
    tokens_in, tokens_out = usage.get("prompt_tokens"), usage.get("completion_tokens")
    failures = []
    if finish != "stop" or not text.strip():
        failures.append(f"finish_reason:{finish}")
    if not isinstance(tokens_in, int) or not isinstance(tokens_out, int):
        failures.append("token_counts_missing")
    elif tokens_in + tokens_out > min(options["num_ctx"], health["max_context"]):
        failures.append("context_exceeded")
    record: dict[str, Any] = {
        "schema": "local_call/v1",
        "at": kst_now().isoformat(),
        "runtime": {"backend": "strata", "model": MODEL, "max_context": health["max_context"]},
        "request": body,
        "byte_bound": bound,
        "response": {"response": text, "done_reason": finish, "prompt_eval_count": tokens_in, "eval_count": tokens_out},
        "failures": failures,
    }
    record["content_hash"] = lc.content_hash(record)
    record["archive_path"] = str(lc._archive(record, cfg))
    if failures:
        raise lc.LocalModelError("check_failed", failures, record)
    return record
