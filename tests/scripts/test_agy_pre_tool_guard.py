"""Tests for scripts/hooks/agy_pre_tool_guard.py."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from scripts.hooks import agy_pre_tool_guard
from scripts.hooks.agy_pre_tool_guard import evaluate_hook

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_blocks_destructive_git_commands():
    for cmd in (
        "git push --force origin main",
        "git push -f origin feat",
        "git reset --hard HEAD~1",
        "git clean -fd",
        "git clean -dfx",
        "git clean -d --force",
        'git -C "repo fixtures" push origin "+HEAD:refs/heads/topic"',
        "git -C . push --force origin topic",
        "git -C . reset --hard HEAD",
        "git -C . clean -fd",
        "git status && git push origin +HEAD:refs/heads/topic",
    ):
        res = evaluate_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}, repo_root=REPO_ROOT)
        assert res["decision"] == "deny", cmd


def test_allows_safe_git_commands():
    for cmd in (
        "git push --force-with-lease origin feat",
        "git clean -nd",
        'git -C "repo fixtures" push --force-with-lease origin HEAD:refs/heads/topic',
        "git -C . status",
    ):
        res = evaluate_hook({"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}, repo_root=REPO_ROOT)
        assert res["decision"] == "allow", cmd


def test_blocks_sqlite3_openai_and_datetime_now_in_nuri():
    assert (
        evaluate_hook(
            {
                "toolCall": {
                    "name": "replace_file_content",
                    "args": {"TargetFile": "nuri/core/db.py", "ReplacementContent": "import sqlite3\n"},
                }
            },
            repo_root=REPO_ROOT,
        )["decision"]
        == "deny"
    )
    assert (
        evaluate_hook(
            {
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": "nuri/llm/other.py", "CodeContent": "import openai\n"},
                }
            },
            repo_root=REPO_ROOT,
        )["decision"]
        == "deny"
    )
    assert (
        evaluate_hook(
            {
                "toolCall": {
                    "name": "multi_replace_file_content",
                    "args": {
                        "TargetFile": "nuri/core/rules.py",
                        "ReplacementChunks": [{"ReplacementContent": "x = datetime.now()\n"}],
                    },
                }
            },
            repo_root=REPO_ROOT,
        )["decision"]
        == "deny"
    )


def test_allows_sole_importers():
    assert (
        evaluate_hook(
            {
                "toolCall": {
                    "name": "replace_file_content",
                    "args": {"TargetFile": "nuri/core/db/connection.py", "ReplacementContent": "import sqlite3\n"},
                }
            },
            repo_root=REPO_ROOT,
        )["decision"]
        == "allow"
    )
    assert (
        evaluate_hook(
            {
                "toolCall": {
                    "name": "replace_file_content",
                    "args": {"TargetFile": "nuri/llm/openai_client.py", "ReplacementContent": "import openai\n"},
                }
            },
            repo_root=REPO_ROOT,
        )["decision"]
        == "allow"
    )


def test_blocks_policy_import_variants():
    for content in ("from sqlite3 import connect", "from openai import OpenAI", "import os, sqlite3"):
        payload = {
            "toolCall": {
                "name": "replace_file_content",
                "args": {"TargetFile": "nuri/core/db.py", "ReplacementContent": content},
            }
        }
        assert evaluate_hook(payload, repo_root=REPO_ROOT)["decision"] == "deny", content


def test_blocks_protected_env_and_portfolio():
    for rel in (".env", "frontend/.env", "frontend/.env.local", "frontend/.env.new", "config/portfolio.yaml"):
        for tool, path_key in (("view_file", "AbsolutePath"), ("write_to_file", "TargetFile")):
            payload = {"toolCall": {"name": tool, "args": {path_key: str(REPO_ROOT / rel), "CodeContent": "X=1"}}}
            assert evaluate_hook(payload, repo_root=REPO_ROOT)["decision"] == "deny", (tool, rel)


def test_allows_templates_and_gitignored_staged_replacement():
    for rel in (".env.example", "frontend/.env.example", ".env.new"):
        payload = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": rel, "CodeContent": "X=1"}}}
        assert evaluate_hook(payload, repo_root=REPO_ROOT)["decision"] == "allow", rel

    for rel, decision in ((".env.example", "allow"), (".env.new", "deny")):
        payload = {"toolCall": {"name": "view_file", "args": {"AbsolutePath": str(REPO_ROOT / rel)}}}
        assert evaluate_hook(payload, repo_root=REPO_ROOT)["decision"] == decision, rel


def test_staged_replacement_must_be_gitignored(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    payload = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": ".env.new", "CodeContent": "X=1"}}}
    assert evaluate_hook(payload, repo_root=tmp_path)["decision"] == "deny"

    (tmp_path / ".gitignore").write_text(".env.new\n", encoding="utf-8")
    assert evaluate_hook(payload, repo_root=tmp_path)["decision"] == "allow"


def test_checks_requested_and_resolved_protected_paths(tmp_path):
    (tmp_path / ".env.local").symlink_to("note.txt")
    (tmp_path / "alias.txt").symlink_to(".env.secret")
    for path in (".env.local", "alias.txt"):
        payload = {"toolCall": {"name": "view_file", "args": {"AbsolutePath": str(tmp_path / path)}}}
        assert evaluate_hook(payload, repo_root=tmp_path)["decision"] == "deny", path


def test_denies_private_content_without_echoing_it():
    content = "/".join(("", "Users", "sample_account", "notes.txt"))
    res = evaluate_hook(
        {"toolCall": {"name": "write_to_file", "args": {"TargetFile": "notes.txt", "CodeContent": content}}},
        repo_root=REPO_ROOT,
    )
    assert res == {"decision": "deny", "reason": "Privacy leak detected (STRATEGY §4.4.1)."}


def test_allows_the_scanner_to_document_its_own_patterns():
    scanner = "scripts/verify/check_privacy_leak.py"
    content = (REPO_ROOT / scanner).read_text(encoding="utf-8")
    for path, decision in ((scanner, "allow"), (f"{scanner}.txt", "deny")):
        payload = {"toolCall": {"name": "write_to_file", "args": {"TargetFile": path, "CodeContent": content}}}
        assert evaluate_hook(payload, repo_root=REPO_ROOT)["decision"] == decision, path


def test_cli_entrypoint_reads_stdin():
    config = json.loads((REPO_ROOT / ".agents/hooks.json").read_text(encoding="utf-8"))
    entry = config["nuri-invariants"]["PreToolUse"][0]
    for name, args in (
        ("run_command", {"CommandLine": "git clean -fd"}),
        ("read_file", {"Path": str(REPO_ROOT / "frontend/.env")}),
        ("view_file", {"AbsolutePath": str(REPO_ROOT / "frontend/.env")}),
    ):
        assert name in entry["matcher"].split("|")
        proc = subprocess.run(
            ["sh", "-c", entry["hooks"][0]["command"]],
            input=json.dumps({"toolCall": {"name": name, "args": args}}),
            text=True,
            capture_output=True,
            cwd=REPO_ROOT / "scripts",
            check=True,
        )
        assert json.loads(proc.stdout)["decision"] == "deny", name


def _documented(name: str, args: dict) -> dict:
    """https://antigravity.google/docs/hooks 의 PreToolUse 입력 형태."""
    return {
        "toolCall": {"id": "call-01", "name": name, "args": args},
        "stepIdx": 3,
        "hookEventName": "PreToolUse",
        "cwd": str(REPO_ROOT),
        "workspacePaths": [str(REPO_ROOT)],
    }


@pytest.mark.parametrize(
    ("name", "args", "decision"),
    [
        ("run_command", {"CommandLine": "git reset --hard HEAD", "WaitMsBeforeAsync": 0}, "deny"),
        ("run_command", {"CommandLine": "git status", "WaitMsBeforeAsync": 0}, "allow"),
        ("read_file", {"Path": str(REPO_ROOT / ".env")}, "deny"),
        ("read_file", {"Path": str(REPO_ROOT / "config/portfolio.yaml"), "StartLine": 1}, "deny"),
        ("read_file", {"Path": str(REPO_ROOT / ".env.example")}, "allow"),
        ("read_file", {"Path": str(REPO_ROOT / ".env.new")}, "deny"),
        ("write_file", {"Path": str(REPO_ROOT / "frontend/.env.local"), "Content": "X=1"}, "deny"),
        ("write_file", {"Path": "nuri/llm/other.py", "Content": "import openai\n", "Overwrite": True}, "deny"),
        ("write_file", {"Path": "nuri/core/rules.py", "Content": "x = datetime.now()\n", "Append": True}, "deny"),
        ("write_file", {"Path": "notes.txt", "Content": "/".join(("", "Users", "sample_account", "a.txt"))}, "deny"),
        ("write_file", {"Path": "nuri/core/db/connection.py", "Content": "import sqlite3\n"}, "allow"),
        ("write_file", {"Path": "notes.txt", "Content": "plain text\n"}, "allow"),
        ("edit_file", {"Path": str(REPO_ROOT / ".env"), "Target": "A=1", "Replacement": "A=2"}, "deny"),
        ("edit_file", {"Path": "nuri/core/db.py", "Target": "pass", "Replacement": "import sqlite3\n"}, "deny"),
        ("edit_file", {"Path": "nuri/core/db.py", "Target": "import sqlite3", "Replacement": "pass\n"}, "allow"),
        ("edit_file", {"Path": "nuri/llm/openai_client.py", "Target": "x", "Replacement": "import openai\n"}, "allow"),
        ("search_web", {"query": "import sqlite3"}, "allow"),
    ],
)
def test_documented_tool_payloads(name, args, decision):
    assert evaluate_hook(_documented(name, args), repo_root=REPO_ROOT)["decision"] == decision


def test_matcher_covers_every_guarded_tool():
    config = json.loads((REPO_ROOT / ".agents/hooks.json").read_text(encoding="utf-8"))
    matcher = set(config["nuri-invariants"]["PreToolUse"][0]["matcher"].split("|"))
    assert {"run_command", "read_file", "write_file", "edit_file"} <= matcher
    assert set(agy_pre_tool_guard._FILE_TOOLS) <= matcher


def _run_main(monkeypatch, capsys, stdin: str) -> tuple[int, dict]:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    rc = agy_pre_tool_guard.main()
    return rc, json.loads(capsys.readouterr().out)


def test_main_denies_on_invalid_json(monkeypatch, capsys):
    rc, out = _run_main(monkeypatch, capsys, "{not json")
    assert rc == 0
    assert out["decision"] == "deny"


def test_main_denies_on_malformed_args(monkeypatch, capsys):
    rc, out = _run_main(monkeypatch, capsys, json.dumps({"toolCall": {"name": "write_file", "args": ["x"]}}))
    assert rc == 0
    assert out == {"decision": "deny", "reason": "Guard error (AttributeError); tool call blocked."}


def test_main_denies_when_evaluation_raises(monkeypatch, capsys):
    def boom(payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(agy_pre_tool_guard, "evaluate_hook", boom)
    rc, out = _run_main(monkeypatch, capsys, json.dumps(_documented("read_file", {"Path": "README.md"})))
    assert rc == 0
    assert out["decision"] == "deny"


def test_main_allows_unrelated_tool(monkeypatch, capsys):
    rc, out = _run_main(monkeypatch, capsys, json.dumps(_documented("search_web", {"query": "x"})))
    assert (rc, out) == (0, {"decision": "allow"})
