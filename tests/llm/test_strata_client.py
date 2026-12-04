import json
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


def test_refuses_prompt_above_server_context_without_posting(session):
    session.get.return_value = health(max_context=100)

    with pytest.raises(lc.LocalModelError, match="prompt_too_long"):
        strata.complete(session, "synthetic prompt", limit=50, temperature=0, timeout=1, prompt_bound=51)

    session.post.assert_not_called()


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
