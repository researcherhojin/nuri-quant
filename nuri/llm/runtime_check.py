"""역할·설정 기반 로컬 LLM 런타임 진단 CLI.

채점 호스트(mini)는 `config/llm_runtime.yaml` 의 고정 Ollama 버전을,
대화형 호스트(mbp)는 `config/llm_interactive.yaml` 의 실제 백엔드(Strata 또는 Ollama 핀)를 읽는다.
Strata 점검은 비침습으로 수행하며 유휴 서버를 임의로 기동하거나 모델을 적재하지 않는다.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

import requests
import yaml

from nuri.llm import local_client as lc
from nuri.llm import strata_client as strata
from nuri.llm import thesis_interactive as ti

CheckMode = Literal["scored", "interactive"]
DEFAULT_STRATA_CONFIG = Path("llm/Strata/engine/strata-unsloth-ud-q4_k_xl.json")
_STRATA_ASSET_FLAGS: frozenset[str] = frozenset({"--pack", "--native"})
_SHELL_ASSIGN_RE = re.compile(r'^(dir|config)="([^"]+)"\s*$')


@dataclass(frozen=True)
class RuntimeCheckResult:
    ok: bool
    mode: CheckMode
    backend: str
    code: str
    detail: str
    action: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_mode(mode: str, env: dict[str, str] | None = None) -> CheckMode:
    """`auto` 는 `NURI_ROLE=production` 이면 `scored`, 그 외에는 `interactive` 로 해석한다."""
    if mode in ("scored", "interactive"):
        return mode  # type: ignore[return-value]
    if mode != "auto":
        raise ValueError(f"unsupported mode: {mode}")
    source = env if env is not None else os.environ
    return "scored" if source.get("NURI_ROLE", "").strip().lower() == "production" else "interactive"


def _ollama_action(mode: CheckMode, code: str, model: str) -> str:
    if code == "not_loopback":
        return "config/llm_runtime.yaml 의 base_url 이 loopback(127.0.0.1/localhost)인지 확인"

    if mode == "scored":
        if code == "runtime_mismatch":
            return "config/llm_runtime.yaml 의 expected.version 갱신 + mini 에서 --canary 재등록 (#2116 절차)"
        if code == "model_missing":
            return f"채점 호스트(mini)에서 `ollama pull {model}` 후 `local_client --runtime` 재확인"
        if code == "ollama_unreachable":
            return "채점 호스트(mini)의 Ollama 서버(127.0.0.1:11434) 기동 상태 확인"
        return "config/llm_runtime.yaml 과 `python -m nuri.llm.local_client --runtime` 출력 확인"

    if code == "runtime_mismatch":
        return "config/llm_interactive.yaml 의 version 갱신 또는 `backend: strata` 전환 확인"
    if code == "model_missing":
        return f"개발 호스트에서 `ollama pull {model}` 또는 config/llm_interactive.yaml 백엔드 확인"
    if code == "ollama_unreachable":
        return "개발 호스트의 Ollama 서버(127.0.0.1:11434) 기동 상태 확인"
    return "config/llm_interactive.yaml 과 개발 호스트의 로컬 Ollama 상태 확인"


def _check_ollama(cfg: dict[str, Any], *, mode: CheckMode, session: Any = None) -> RuntimeCheckResult:
    model = str(cfg.get("model", ""))
    base_url = str(cfg.get("base_url", ""))
    if not lc.is_loopback(base_url):
        return RuntimeCheckResult(
            ok=False,
            mode=mode,
            backend="ollama",
            code="not_loopback",
            detail=base_url,
            action=_ollama_action(mode, "not_loopback", model),
        )
    try:
        if session is not None:
            rt = lc.read_runtime(cfg, session)
        else:
            with lc._session() as active:
                rt = lc.read_runtime(cfg, active)
        lc.check_runtime(rt, cfg)
    except lc.LocalModelError as exc:
        return RuntimeCheckResult(
            ok=False,
            mode=mode,
            backend="ollama",
            code=exc.code,
            detail=str(exc.detail),
            action=_ollama_action(mode, exc.code, model),
        )
    except requests.RequestException as exc:
        return RuntimeCheckResult(
            ok=False,
            mode=mode,
            backend="ollama",
            code="ollama_unreachable",
            detail=type(exc).__name__,
            action=_ollama_action(mode, "ollama_unreachable", model),
        )
    return RuntimeCheckResult(
        ok=True,
        mode=mode,
        backend="ollama",
        code="ok",
        detail=f"{rt.version} ({rt.digest[:12]})",
        action="",
    )


def _discover_strata_config(launcher: Path) -> Path:
    """`~/.local/bin/strata` 의 `config=...` 선언을 우선 읽고 없으면 기본 경로를 쓴다."""
    home = str(Path.home())
    try:
        text = launcher.read_text(errors="ignore")
    except OSError:
        return Path.home() / DEFAULT_STRATA_CONFIG
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = _SHELL_ASSIGN_RE.match(line.strip())
        if match:
            values[match.group(1)] = match.group(2)
    raw_config = values.get("config")
    if not raw_config:
        return Path.home() / DEFAULT_STRATA_CONFIG
    base_dir = values.get("dir", "").replace("$HOME", home)
    resolved = raw_config.replace("$HOME", home).replace("$dir", base_dir)
    return Path(resolved).expanduser()


def _missing_strata_assets(data: dict[str, Any]) -> list[str]:
    required: list[str] = []
    tokenizer = data.get("tokenizer")
    if isinstance(tokenizer, str) and tokenizer:
        required.append(tokenizer)
    args = data.get("args")
    if isinstance(args, list):
        for idx, item in enumerate(args):
            if item in _STRATA_ASSET_FLAGS and idx + 1 < len(args):
                target = args[idx + 1]
                if isinstance(target, str) and target:
                    required.append(target)
    return [path for path in required if not Path(path).exists()]


def _check_strata_config(config_path: Path) -> RuntimeCheckResult:
    if not config_path.is_file():
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_config_missing",
            detail=str(config_path),
            action=f"개발 호스트의 Strata 설정 파일 확인 ({config_path})",
        )
    try:
        data = json.loads(config_path.read_text())
    except (OSError, ValueError) as exc:
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_config_invalid",
            detail=type(exc).__name__,
            action=f"Strata 설정 파일 JSON 구문 확인 ({config_path})",
        )
    if not isinstance(data, dict) or data.get("model_name") != strata.MODEL:
        got = data.get("model_name") if isinstance(data, dict) else None
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_model_mismatch",
            detail=f"got={got!r}, expected={strata.MODEL!r}",
            action=f"Strata 설정의 model_name 이 {strata.MODEL} 인지 확인 (`strata status`)",
        )
    exe = data.get("exe")
    if not isinstance(exe, str) or not exe or not os.access(exe, os.X_OK):
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_binary_missing",
            detail=str(exe or ""),
            action="Strata 엔진 바이너리 경로 및 실행 권한 확인 (`strata status`)",
        )
    missing_assets = _missing_strata_assets(data)
    if missing_assets:
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_assets_missing",
            detail=", ".join(missing_assets),
            action="개발 호스트의 Strata 모델 가중치·토크나이저 경로 확인 (`strata status`)",
        )
    return RuntimeCheckResult(
        ok=True,
        mode="interactive",
        backend="strata",
        code="ok",
        detail=f"stopped (ready: {strata.MODEL})",
        action="",
    )


def _check_strata(
    *,
    session: requests.Session | None = None,
    launcher_path: Path | None = None,
    strata_config_path: Path | None = None,
) -> RuntimeCheckResult:
    launcher = launcher_path if launcher_path is not None else strata.launcher()
    if not os.access(launcher, os.X_OK):
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_launcher_missing",
            detail=str(launcher),
            action="개발 호스트에 `~/.local/bin/strata` 설치 및 실행 권한 확인",
        )

    def _probe(active: requests.Session) -> dict[str, Any]:
        active.trust_env = False
        return strata._health(active)

    try:
        if session is not None:
            health = _probe(session)
        else:
            with requests.Session() as active:
                health = _probe(active)
    except requests.ConnectionError:
        config_path = strata_config_path if strata_config_path is not None else _discover_strata_config(launcher)
        return _check_strata_config(config_path)
    except lc.LocalModelError as exc:
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code=exc.code,
            detail=str(exc.detail),
            action=f"실행 중인 Strata 서버 상태 및 모델({strata.MODEL}) 확인 (`strata status`)",
        )
    except requests.RequestException as exc:
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="strata",
            code="strata_health",
            detail=type(exc).__name__,
            action="실행 중인 Strata 서버 응답 확인 (`strata status`)",
        )

    return RuntimeCheckResult(
        ok=True,
        mode="interactive",
        backend="strata",
        code="ok",
        detail=f"running (loaded={health['loaded']}, model={health['model']})",
        action="",
    )


def check_runtime_status(
    *,
    mode: str = "auto",
    runtime_path: Path = lc.CONFIG_PATH,
    interactive_path: Path = ti.INTERACTIVE_RUNTIME_PATH,
    session: Any = None,
    launcher_path: Path | None = None,
    strata_config_path: Path | None = None,
) -> RuntimeCheckResult:
    """역할에 맞는 설정 파일을 읽어 현재 호스트의 로컬 LLM 런타임을 비침습 점검한다."""
    resolved = resolve_mode(mode)
    cfg = lc.load_config(runtime_path)
    if resolved == "scored":
        return _check_ollama(cfg, mode="scored", session=session)

    try:
        interactive_cfg = ti.interactive_config(cfg, path=interactive_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return RuntimeCheckResult(
            ok=False,
            mode="interactive",
            backend="unknown",
            code="interactive_config_invalid",
            detail=str(exc),
            action="config/llm_interactive.yaml 형식 확인 (`backend: strata` 또는 `version: x.y.z`)",
        )

    if interactive_cfg.get("expected", {}).get("backend") == "strata":
        return _check_strata(session=session, launcher_path=launcher_path, strata_config_path=strata_config_path)
    return _check_ollama(interactive_cfg, mode="interactive", session=session)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Role- and config-aware local LLM runtime check.")
    parser.add_argument(
        "--mode",
        choices=("auto", "scored", "interactive"),
        default="auto",
        help="scored checks config/llm_runtime.yaml; interactive reads config/llm_interactive.yaml",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="print machine-readable JSON result")
    args = parser.parse_args(argv)

    result = check_runtime_status(mode=args.mode)
    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    elif result.ok:
        print(f"runtime: ok ({result.mode}/{result.backend}: {result.detail})")
    else:
        print(f"refused: {result.code}: {result.detail}", file=sys.stderr)
        if result.action:
            print(f"action: {result.action}", file=sys.stderr)
    return 0 if result.ok else 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
