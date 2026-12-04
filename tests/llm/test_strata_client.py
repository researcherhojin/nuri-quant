import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import requests

from nuri.llm import local_client as lc
from nuri.llm import strata_client as strata


def response(status_code: int, **body) -> requests.Response:
    result = requests.Response()
    result.status_code = status_code
    result._content = json.dumps(body).encode()
    return result


def health(*, loaded: bool = True, model: str = strata.MODEL, max_context: int = 32768) -> requests.Response:
    return response(200, service="strata", loaded=loaded, model=model, max_context=max_context)


@pytest.fixture
def session(monkeypatch, tmp_path):
    client = MagicMock(spec=requests.Session)
    client.__enter__.return_value = client
    monkeypatch.setattr(strata.requests, "Session", lambda: client)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return client


def test_loads_model_on_a_running_server_without_stopping_it(monkeypatch, session):
    session.get.side_effect = [health(loaded=False), health()]
    session.post.return_value = response(200, status="loaded")
    launch = Mock()
    monkeypatch.setattr(strata.subprocess, "run", launch)

    with strata.server() as active:
        assert active is session
        assert active.trust_env is False

    assert session.get.call_count == 2
    session.post.assert_called_once_with(f"{strata.BASE_URL}/load", json={}, timeout=150, allow_redirects=False)
    launch.assert_not_called()


def test_wrong_model_is_rejected_before_loading(monkeypatch, session):
    session.get.return_value = health(loaded=False, model="wrong-model")
    launch = Mock()
    monkeypatch.setattr(strata.subprocess, "run", launch)

    with pytest.raises(lc.LocalModelError, match="strata_model_unavailable"), strata.server():
        pytest.fail("wrong model accepted")

    session.post.assert_not_called()
    launch.assert_not_called()


@pytest.mark.parametrize("on_path", [True, False])
def test_launcher_resolution(monkeypatch, tmp_path, on_path):
    installed = tmp_path / "bin/strata"
    monkeypatch.setattr(strata.shutil, "which", lambda name: str(installed) if on_path else None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert strata.launcher() == (installed if on_path else tmp_path / ".local/bin/strata")


@pytest.mark.parametrize(
    ("health_response", "error_code"),
    [
        (response(503), "strata_health"),
        (health(max_context=0), "strata_health"),
        (response(200, service="strata", model=strata.MODEL, loaded="true", max_context=32768), "strata_health"),
    ],
)
def test_bad_health_prevents_generation(session, health_response, error_code):
    session.get.return_value = health_response
    with pytest.raises(lc.LocalModelError, match=error_code):
        strata.complete(session, "synthetic prompt", limit=64, temperature=0, timeout=1)
    session.post.assert_not_called()


@pytest.mark.parametrize(("load_status", "error_code"), [(503, "strata_load"), (200, "strata_model_unavailable")])
def test_load_must_succeed_and_make_the_model_ready(session, load_status, error_code):
    session.get.return_value = health(loaded=False)
    session.post.return_value = response(load_status)

    with pytest.raises(lc.LocalModelError, match=error_code), strata.server():
        pytest.fail("model remained unloaded")

    assert session.post.call_count == 1
    assert session.get.call_count == (1 if load_status == 503 else 2)


def test_only_stops_server_started_by_this_context(monkeypatch, session, tmp_path):
    session.get.side_effect = [requests.ConnectionError(), health()]
    launcher = tmp_path / "strata"
    launch = Mock()
    monkeypatch.setattr(strata, "launcher", lambda: launcher)
    monkeypatch.setattr(strata.subprocess, "run", launch)

    with pytest.raises(ValueError, match="generation failed"), strata.server():
        raise ValueError("generation failed")

    assert [entry.args[0] for entry in launch.call_args_list] == [
        [str(launcher), "start", "quiet"],
        [str(launcher), "stop"],
    ]


def test_cleanup_timeout_preserves_the_generation_error(monkeypatch, session, tmp_path, caplog):
    session.get.side_effect = [requests.ConnectionError(), health()]
    launcher = tmp_path / "strata"
    monkeypatch.setattr(strata, "launcher", lambda: launcher)
    monkeypatch.setattr(
        strata.subprocess, "run", Mock(side_effect=[None, subprocess.TimeoutExpired([str(launcher), "stop"], 100)])
    )

    with pytest.raises(ValueError, match="generation failed"), strata.server():
        raise ValueError("generation failed")

    assert "TimeoutExpired" in caplog.text


def test_refuses_prompt_above_server_context_without_posting(session):
    session.get.return_value = health(max_context=100)

    with pytest.raises(lc.LocalModelError, match="prompt_too_long"):
        strata.complete(session, "synthetic prompt", limit=50, temperature=0, timeout=1, prompt_bound=51)

    session.post.assert_not_called()


@pytest.mark.parametrize(
    ("status", "schema", "expected_error"),
    [
        (302, None, lc.LocalModelError),
        (502, None, requests.HTTPError),
        (502, {"type": "object"}, requests.HTTPError),
    ],
)
def test_completion_rejects_redirects_and_generic_gateway_errors(session, status, schema, expected_error):
    session.get.return_value = health()
    session.post.return_value = response(status, error={"code": "upstream_failure"})

    with pytest.raises(expected_error):
        strata.complete(session, "synthetic prompt", limit=64, temperature=0, timeout=1, schema=schema)

    request = session.post.call_args.kwargs
    assert request["allow_redirects"] is False
    assert ("response_format" in request["json"]) == (schema is not None)


def test_generate_checks_configured_context_before_contacting_server(session):
    cfg = lc.load_config()
    cfg["options"]["num_ctx"] = cfg["options"]["num_predict"]
    with pytest.raises(lc.LocalModelError, match="prompt_too_long"):
        strata.generate("synthetic prompt", cfg=cfg, schema={"type": "object"}, session=session)
    session.get.assert_not_called()
    session.post.assert_not_called()


@pytest.mark.parametrize("usage_overflows_context", [False, True])
def test_generate_archives_valid_output_and_rejects_usage_above_context(session, tmp_path, usage_overflows_context):
    cfg = lc.load_config()
    cfg["archive_dir"] = str(tmp_path)
    context = cfg["options"]["num_ctx"]
    session.get.return_value = health()
    session.post.return_value = response(
        200,
        choices=[{"finish_reason": "stop", "message": {"content": '{"status":"ready"}'}}],
        usage={"prompt_tokens": context if usage_overflows_context else 20, "completion_tokens": 8},
    )
    if usage_overflows_context:
        with pytest.raises(lc.LocalModelError, match="context_exceeded"):
            strata.generate("synthetic prompt", cfg=cfg, schema={"type": "object"}, session=session)
    else:
        record = strata.generate("synthetic prompt", cfg=cfg, schema={"type": "object"}, session=session)
        saved = json.loads(Path(record["archive_path"]).read_text())
        assert saved["response"]["response"] == '{"status":"ready"}'
        assert saved["failures"] == []


def test_structured_failure_is_archived_for_stage_retry(session, tmp_path):
    session.get.return_value = health()
    session.post.return_value = response(502, error={"code": "structured_output_failed"})
    cfg = lc.load_config() | {"archive_dir": str(tmp_path)}
    schema = {"type": "object"}

    with pytest.raises(lc.LocalModelError, match="check_failed") as failed:
        strata.generate("synthetic prompt", cfg=cfg, schema=schema, session=session)

    record = failed.value.record
    assert record is not None
    assert "finish_reason:structured_output_failed" in record["failures"]
    saved = json.loads(Path(record["archive_path"]).read_text())
    assert saved["content_hash"] == record["content_hash"]
    request = session.post.call_args.kwargs
    assert request["allow_redirects"] is False
    assert request["json"]["response_format"]["json_schema"]["schema"] == schema
