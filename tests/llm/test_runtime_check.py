import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from nuri.llm import local_client as lc
from nuri.llm import runtime_check as rc
from nuri.llm import strata_client as strata


def _response(status_code: int, **body) -> requests.Response:
    res = requests.Response()
    res.status_code = status_code
    res._content = json.dumps(body).encode()
    return res


def _write_runtime_yaml(tmp_path: Path, *, version: str = "0.40.18", digest: str = "a" * 64) -> Path:
    path = tmp_path / "llm_runtime.yaml"
    path.write_text(
        f"base_url: http://127.0.0.1:11434\n"
        f"model: gemma4:26b-a4b-it-qat\n"
        f"expected:\n"
        f"  version: {version}\n"
        f"  digest: {digest}\n"
    )
    return path


def _write_interactive_yaml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "llm_interactive.yaml"
    path.write_text(body)
    return path


def _make_executable(path: Path) -> Path:
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _ollama_session(version: str = "0.40.18", digest: str = "a" * 64, *, include_model: bool = True) -> MagicMock:
    session = MagicMock(spec=requests.Session)
    models = [{"name": "gemma4:26b-a4b-it-qat", "digest": digest}] if include_model else []

    def _get(url: str, **_kwargs):
        if url.endswith("/api/version"):
            return _response(200, version=version)
        if url.endswith("/api/tags"):
            return _response(200, models=models)
        raise AssertionError(f"unexpected url: {url}")

    session.get.side_effect = _get
    return session


def test_resolve_mode_uses_nuri_role():
    assert rc.resolve_mode("auto", {"NURI_ROLE": "production"}) == "scored"
    assert rc.resolve_mode("auto", {"NURI_ROLE": "development"}) == "interactive"
    assert rc.resolve_mode("auto", {}) == "interactive"
    assert rc.resolve_mode("scored", {}) == "scored"
    assert rc.resolve_mode("interactive", {"NURI_ROLE": "production"}) == "interactive"
    with pytest.raises(ValueError, match="unsupported mode"):
        rc.resolve_mode("bogus", {})


def test_scored_ollama_ok(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)
    result = rc.check_runtime_status(mode="scored", runtime_path=rt_path, session=_ollama_session())
    assert result.ok is True
    assert result.mode == "scored"
    assert result.backend == "ollama"
    assert result.code == "ok"


def test_scored_ollama_failure_actions_match_root_cause(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)

    mismatch = rc.check_runtime_status(mode="scored", runtime_path=rt_path, session=_ollama_session(version="0.40.19"))
    assert mismatch.ok is False
    assert mismatch.code == "runtime_mismatch"
    assert "llm_runtime.yaml" in mismatch.action
    assert "--canary" in mismatch.action

    missing = rc.check_runtime_status(mode="scored", runtime_path=rt_path, session=_ollama_session(include_model=False))
    assert missing.ok is False
    assert missing.code == "model_missing"
    assert "ollama pull" in missing.action
    assert "--canary" not in missing.action

    down_session = MagicMock(spec=requests.Session)
    down_session.get.side_effect = requests.ConnectionError("refused")
    down = rc.check_runtime_status(mode="scored", runtime_path=rt_path, session=down_session)
    assert down.ok is False
    assert down.code == "ollama_unreachable"


def test_interactive_strata_stopped_validates_config_without_starting_server(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)
    inter_path = _write_interactive_yaml(tmp_path, "backend: strata\n")
    launcher = _make_executable(tmp_path / "strata")
    engine_bin = _make_executable(tmp_path / "strata-bin")
    strata_cfg = tmp_path / "strata.json"
    strata_cfg.write_text(json.dumps({"model_name": strata.MODEL, "exe": str(engine_bin)}))

    session = MagicMock(spec=requests.Session)
    session.get.side_effect = requests.ConnectionError("stopped")

    result = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=session,
        launcher_path=launcher,
        strata_config_path=strata_cfg,
    )
    assert result.ok is True
    assert result.backend == "strata"
    assert result.code == "ok"
    assert "stopped" in result.detail
    session.post.assert_not_called()


def test_interactive_strata_running_server_does_not_load_model(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)
    inter_path = _write_interactive_yaml(tmp_path, "backend: strata\n")
    launcher = _make_executable(tmp_path / "strata")

    session = MagicMock(spec=requests.Session)
    session.get.return_value = _response(200, service="strata", loaded=False, model=strata.MODEL, max_context=262144)

    result = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=session,
        launcher_path=launcher,
    )
    assert result.ok is True
    assert result.backend == "strata"
    assert "running" in result.detail
    session.post.assert_not_called()


def test_interactive_strata_error_modes(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)
    inter_path = _write_interactive_yaml(tmp_path, "backend: strata\n")
    missing_launcher = tmp_path / "missing-strata"

    no_launcher = rc.check_runtime_status(
        mode="interactive", runtime_path=rt_path, interactive_path=inter_path, launcher_path=missing_launcher
    )
    assert no_launcher.ok is False
    assert no_launcher.code == "strata_launcher_missing"

    launcher = _make_executable(tmp_path / "strata")
    stopped = MagicMock(spec=requests.Session)
    stopped.get.side_effect = requests.ConnectionError("stopped")

    no_cfg = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher,
        strata_config_path=tmp_path / "absent.json",
    )
    assert no_cfg.ok is False
    assert no_cfg.code == "strata_config_missing"

    bad_model_cfg = tmp_path / "bad_model.json"
    bad_model_cfg.write_text(json.dumps({"model_name": "other-model", "exe": str(launcher)}))
    wrong_model = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher,
        strata_config_path=bad_model_cfg,
    )
    assert wrong_model.ok is False
    assert wrong_model.code == "strata_model_mismatch"

    bad_bin_cfg = tmp_path / "bad_bin.json"
    bad_bin_cfg.write_text(json.dumps({"model_name": strata.MODEL, "exe": str(tmp_path / "no-bin")}))
    missing_bin = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher,
        strata_config_path=bad_bin_cfg,
    )
    assert missing_bin.ok is False
    assert missing_bin.code == "strata_binary_missing"

    wrong_running = MagicMock(spec=requests.Session)
    wrong_running.get.return_value = _response(200, service="strata", loaded=True, model="other", max_context=32768)
    bad_running = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=wrong_running,
        launcher_path=launcher,
    )
    assert bad_running.ok is False
    assert bad_running.code == "strata_model_unavailable"


def test_interactive_ollama_pin_and_invalid_config(tmp_path):
    rt_path = _write_runtime_yaml(tmp_path, version="0.40.18")
    inter_path = _write_interactive_yaml(tmp_path, 'version: "0.40.19"\n')

    ok_res = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=_ollama_session(version="0.40.19"),
    )
    assert ok_res.ok is True
    assert ok_res.backend == "ollama"

    mismatch = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=_ollama_session(version="0.40.20"),
    )
    assert mismatch.ok is False
    assert mismatch.code == "runtime_mismatch"
    assert "llm_interactive.yaml" in mismatch.action
    assert "--canary" not in mismatch.action

    invalid_path = _write_interactive_yaml(tmp_path, "backend: unknown\n")
    invalid = rc.check_runtime_status(mode="interactive", runtime_path=rt_path, interactive_path=invalid_path)
    assert invalid.ok is False
    assert invalid.code == "interactive_config_invalid"


def test_ollama_action_covers_all_codes_and_modes():
    assert "loopback" in rc._ollama_action("scored", "not_loopback", "gemma4")
    assert "llm_runtime.yaml" in rc._ollama_action("scored", "unexpected_code", "gemma4")
    assert "ollama pull" in rc._ollama_action("interactive", "model_missing", "gemma4")
    assert "11434" in rc._ollama_action("interactive", "ollama_unreachable", "gemma4")
    assert "llm_interactive.yaml" in rc._ollama_action("interactive", "unexpected_code", "gemma4")


def test_ollama_rejects_non_loopback_before_http(tmp_path):
    rt_path = tmp_path / "llm_runtime.yaml"
    rt_path.write_text("base_url: http://10.0.0.5:11434\nmodel: gemma4:26b-a4b-it-qat\nexpected:\n  version: 0.40.18\n")
    session = MagicMock(spec=requests.Session)
    res = rc.check_runtime_status(mode="scored", runtime_path=rt_path, session=session)
    assert res.ok is False
    assert res.code == "not_loopback"
    session.get.assert_not_called()


def test_strata_config_discovery_and_missing_assets(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    launcher_with_cfg = _make_executable(tmp_path / "strata-custom")
    launcher_with_cfg.write_text(
        '#!/bin/zsh\ndir="$HOME/custom/Strata"\nconfig="$dir/engine/custom.json"\n',
    )
    assert rc._discover_strata_config(launcher_with_cfg) == tmp_path / "custom/Strata/engine/custom.json"

    launcher_plain = _make_executable(tmp_path / "strata-plain")
    assert rc._discover_strata_config(launcher_plain) == tmp_path / rc.DEFAULT_STRATA_CONFIG

    assert rc._discover_strata_config(tmp_path / "unreadable-dir") == tmp_path / rc.DEFAULT_STRATA_CONFIG

    rt_path = _write_runtime_yaml(tmp_path)
    inter_path = _write_interactive_yaml(tmp_path, "backend: strata\n")
    engine_bin = _make_executable(tmp_path / "strata-bin")
    existing_tok = tmp_path / "tokenizer"
    existing_tok.mkdir()
    existing_pack = tmp_path / "pack"
    existing_pack.mkdir()
    existing_native = tmp_path / "native.gguf"
    existing_native.write_text("gguf")

    ok_cfg = tmp_path / "ok.json"
    ok_cfg.write_text(
        json.dumps(
            {
                "model_name": strata.MODEL,
                "exe": str(engine_bin),
                "tokenizer": str(existing_tok),
                "args": ["--pack", str(existing_pack), "--native", str(existing_native), "--vision", "--native", 123],
            }
        )
    )
    stopped = MagicMock(spec=requests.Session)
    stopped.get.side_effect = requests.ConnectionError("stopped")
    ok_res = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher_plain,
        strata_config_path=ok_cfg,
    )
    assert ok_res.ok is True

    missing_cfg = tmp_path / "missing_assets.json"
    missing_cfg.write_text(
        json.dumps(
            {
                "model_name": strata.MODEL,
                "exe": str(engine_bin),
                "tokenizer": str(tmp_path / "gone-tok"),
                "args": ["--pack", str(tmp_path / "gone-pack")],
            }
        )
    )
    missing_res = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher_plain,
        strata_config_path=missing_cfg,
    )
    assert missing_res.ok is False
    assert missing_res.code == "strata_assets_missing"
    assert "gone-tok" in missing_res.detail
    assert "gone-pack" in missing_res.detail

    discovered_res = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=stopped,
        launcher_path=launcher_with_cfg,
    )
    assert discovered_res.ok is False
    assert discovered_res.code == "strata_config_missing"
    assert "custom/Strata/engine/custom.json" in discovered_res.detail


def test_default_sessions_and_strata_edge_errors(monkeypatch, tmp_path):
    rt_path = _write_runtime_yaml(tmp_path)
    inter_path = _write_interactive_yaml(tmp_path, "backend: strata\n")
    launcher = _make_executable(tmp_path / "strata")

    ollama_ctx = MagicMock(spec=requests.Session)
    ollama_ctx.__enter__.return_value = _ollama_session()
    monkeypatch.setattr(lc, "_session", lambda: ollama_ctx)
    assert rc.check_runtime_status(mode="scored", runtime_path=rt_path).ok is True

    invalid_json = tmp_path / "invalid.json"
    invalid_json.write_text("{not-json")
    session_cls = requests.Session
    strata_ctx = MagicMock(spec=session_cls)
    strata_ctx.__enter__.return_value = strata_ctx
    strata_ctx.get.side_effect = requests.ConnectionError("stopped")
    monkeypatch.setattr(rc.requests, "Session", lambda: strata_ctx)

    bad_json = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        launcher_path=launcher,
        strata_config_path=invalid_json,
    )
    assert bad_json.ok is False
    assert bad_json.code == "strata_config_invalid"

    timeout_session = MagicMock(spec=session_cls)
    timeout_session.get.side_effect = requests.Timeout("slow")
    timed_out = rc.check_runtime_status(
        mode="interactive",
        runtime_path=rt_path,
        interactive_path=inter_path,
        session=timeout_session,
        launcher_path=launcher,
    )
    assert timed_out.ok is False
    assert timed_out.code == "strata_health"


def test_cli_json_and_text_output(monkeypatch, capsys):
    ok_result = rc.RuntimeCheckResult(
        ok=True, mode="interactive", backend="strata", code="ok", detail="stopped (ready)", action=""
    )
    monkeypatch.setattr(rc, "check_runtime_status", lambda **_kwargs: ok_result)

    assert rc.main(["--mode", "interactive", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["backend"] == "strata"

    assert rc.main(["--mode", "interactive"]) == 0
    assert "runtime: ok (interactive/strata: stopped (ready))" in capsys.readouterr().out

    fail_result = rc.RuntimeCheckResult(
        ok=False,
        mode="scored",
        backend="ollama",
        code="model_missing",
        detail="gemma4:26b-a4b-it-qat",
        action="ollama pull gemma4:26b-a4b-it-qat",
    )
    monkeypatch.setattr(rc, "check_runtime_status", lambda **_kwargs: fail_result)

    assert rc.main(["--mode", "scored"]) == 2
    captured = capsys.readouterr()
    assert "refused: model_missing: gemma4:26b-a4b-it-qat" in captured.err
    assert "action: ollama pull gemma4:26b-a4b-it-qat" in captured.err

    fail_no_action = rc.RuntimeCheckResult(
        ok=False, mode="scored", backend="ollama", code="unknown", detail="err", action=""
    )
    monkeypatch.setattr(rc, "check_runtime_status", lambda **_kwargs: fail_no_action)
    assert rc.main(["--mode", "scored"]) == 2
    captured_no_action = capsys.readouterr()
    assert "refused: unknown: err" in captured_no_action.err
    assert "action:" not in captured_no_action.err
    assert lc.CONFIG_PATH == Path("config/llm_runtime.yaml")
