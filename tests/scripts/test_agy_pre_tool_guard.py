"""Tests for scripts/hooks/agy_pre_tool_guard.py."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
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
    entry = _hook_entry()
    for name, args in (
        ("run_command", {"CommandLine": "git clean -fd"}),
        ("read_file", {"Path": str(REPO_ROOT / "frontend/.env")}),
        ("view_file", {"AbsolutePath": str(REPO_ROOT / "frontend/.env")}),
    ):
        assert name in entry["matcher"].split("|")
        rc, out = _run_hook_command(_payload(name, args), cwd=REPO_ROOT / "scripts")
        assert (rc, out["decision"]) == (0, "deny"), name


# 워크스페이스 훅은 non-zero exit·빈 출력·잘못된 JSON·실행 파일 없음에서 fail open 한다.
# hooks.json 의 명령 문자열을 그대로 sh 로 돌려, 가드가 못 뜨는 경우마다 exit 0 + deny 인지 본다.
_POSIX_SH = shutil.which("dash") or "/bin/sh"
_SHELLS = [
    pytest.param(["/bin/bash", "-O", "xpg_echo", "-c"], id="macos-sh-equivalent"),
    pytest.param([_POSIX_SH, "-c"], id="posix-sh"),
]
_SQLITE_REASON = "sqlite3 may only be imported in nuri/core/db/connection.py (AGENTS.md Rule #1)."


def _hook_entry() -> dict:
    config = json.loads((REPO_ROOT / ".agents/hooks.json").read_text(encoding="utf-8"))
    return config["nuri-invariants"]["PreToolUse"][0]


def _payload(name: str, args: dict) -> dict:
    return {"toolCall": {"name": name, "args": args}}


def _run_hook_command(
    payload: dict, cwd: Path, path: str | None = None, shell: list[str] | None = None
) -> tuple[int, dict]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if path is not None:
        env["PATH"] = path
    proc = subprocess.run(
        [*(shell or ["/bin/sh", "-c"]), _hook_entry()["hooks"][0]["command"]],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=cwd,
        env=env,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def _bin_dir(tmp_path: Path, *, git: bool, python3: str | None = "real") -> str:
    """git·python3 만 골라 담은 PATH (macOS 는 둘 다 /usr/bin 이라 PATH 로는 따로 뺄 수 없다)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if git:
        git_path = shutil.which("git")
        assert git_path
        (bin_dir / "git").symlink_to(git_path)
    if python3 == "real":
        (bin_dir / "python3").symlink_to(sys.executable)
    elif python3 is not None:
        fake = bin_dir / "python3"
        fake.write_text(f"#!/bin/sh\n{python3}\n", encoding="utf-8")
        fake.chmod(0o755)
    return str(bin_dir)


_MULTILINE_SQLITE = _payload("write_file", {"Path": "nuri/x.py", "Content": "import os\nimport sqlite3\n"})


@pytest.mark.parametrize("shell", _SHELLS)
def test_hook_command_allows_and_denies_end_to_end(shell, tmp_path):
    path = _bin_dir(tmp_path, git=True)
    rc, out = _run_hook_command(_payload("run_command", {"CommandLine": "git status"}), REPO_ROOT, path, shell)
    assert (rc, out) == (0, {"decision": "allow"})
    # 개행을 품은 payload 가 python 까지 그대로 가야 sqlite3 사유로 막힌다.
    rc, out = _run_hook_command(_MULTILINE_SQLITE, REPO_ROOT, path, shell)
    assert (rc, out) == (0, {"decision": "deny", "reason": _SQLITE_REASON})


@pytest.mark.parametrize("shell", _SHELLS)
def test_hook_command_runs_from_agents_dir_without_git(shell, tmp_path):
    # ACP 문서: 훅 명령은 hooks.json 이 있는 디렉터리에서 시작한다.
    path = _bin_dir(tmp_path, git=False)
    rc, out = _run_hook_command(_payload("read_file", {"Path": "README.md"}), REPO_ROOT / ".agents", path, shell)
    assert (rc, out) == (0, {"decision": "allow"})
    rc, out = _run_hook_command(_MULTILINE_SQLITE, REPO_ROOT / ".agents", path, shell)
    assert (rc, out) == (0, {"decision": "deny", "reason": _SQLITE_REASON})


_DID_NOT_RUN = {"decision": "deny", "reason": "Antigravity guard did not run; tool call blocked."}
_SAFE = _payload("run_command", {"CommandLine": "git status"})


@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("git", [True, False], ids=["git", "no-git"])
def test_hook_command_denies_outside_a_checkout(shell, git, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    assert _run_hook_command(_SAFE, work, _bin_dir(tmp_path, git=git), shell) == (0, _DID_NOT_RUN)


@pytest.mark.parametrize("shell", _SHELLS)
def test_hook_command_denies_when_script_is_missing(shell, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".agents").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    path = _bin_dir(tmp_path, git=True)
    for cwd in (repo, repo / ".agents"):
        assert _run_hook_command(_SAFE, cwd, path, shell) == (0, _DID_NOT_RUN), cwd


@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize(
    "python3",
    [None, "exit 1", "kill -9 $$", "exit 0", "echo oops", 'printf \'{"decision": "allow"}\'; exit 1'],
    ids=["missing", "exit-1", "killed", "no-output", "garbage", "allow-then-fail"],
)
def test_hook_command_denies_when_interpreter_fails(shell, python3, tmp_path):
    path = _bin_dir(tmp_path, git=True, python3=python3)
    assert _run_hook_command(_SAFE, REPO_ROOT, path, shell) == (0, _DID_NOT_RUN)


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


def _edits(path: str, *replacements: object) -> dict:
    """여러 곳을 한 번에 고치는 edit_file 입력 (Edits: [{Target, Replacement}, ...])."""
    edits = [{"Target": f"t{i}", "Replacement": text} for i, text in enumerate(replacements)]
    return _documented("edit_file", {"Path": path, "Edits": edits})


_PRIVATE_TEXT = "/".join(("", "Users", "sample_account", "a.txt"))
_OPENAI_REASON = "openai may only be imported in nuri/llm/openai_client.py (AGENTS.md Rule #6)."
_NOW_REASON = "Direct datetime.now() is forbidden in nuri/; use kst_now()/today_kst()/utc_now() (Rule #3)."
_PRIVACY_REASON = "Privacy leak detected (STRATEGY §4.4.1)."


@pytest.mark.parametrize("before", [(), ("pass\n", None)], ids=["only-entry", "later-entry"])
@pytest.mark.parametrize(
    ("path", "bad", "reason"),
    [
        ("nuri/x.py", "import sqlite3\n", _SQLITE_REASON),
        ("nuri/x.py", "import openai\n", _OPENAI_REASON),
        ("nuri/x.py", "x = datetime.now()\n", _NOW_REASON),
        ("notes.txt", _PRIVATE_TEXT, _PRIVACY_REASON),
    ],
    ids=["sqlite3", "openai", "datetime-now", "privacy"],
)
def test_edit_file_edits_blocks_violations(path, bad, reason, before):
    res = evaluate_hook(_edits(path, *before, bad), repo_root=REPO_ROOT)
    assert res == {"decision": "deny", "reason": reason}


@pytest.mark.parametrize(
    ("path", "replacements"),
    [
        ("nuri/x.py", ("import os\n", "pass\n")),
        ("nuri/x.py", (None,)),
        ("nuri/x.py", ()),
        ("nuri/core/db/connection.py", ("import sqlite3\n",)),
        ("nuri/llm/openai_client.py", ("import openai\n",)),
        (".env.new", (_PRIVATE_TEXT,)),
        ("data/llm_consults/notes.md", (_PRIVATE_TEXT,)),
    ],
    ids=["benign", "null-replacement", "empty-list", "sqlite3-owner", "openai-owner", "staged-env", "gitignored"],
)
def test_edit_file_edits_allows_permitted_content(path, replacements):
    assert evaluate_hook(_edits(path, *replacements), repo_root=REPO_ROOT) == {"decision": "allow"}


@pytest.mark.parametrize("path", [".env", "config/portfolio.yaml"])
def test_edit_file_edits_blocks_protected_paths(path):
    res = evaluate_hook(_edits(str(REPO_ROOT / path), "X=1"), repo_root=REPO_ROOT)
    assert res == {"decision": "deny", "reason": f"Protected file cannot be accessed directly: {path}"}


@pytest.mark.parametrize(
    ("replacement", "edits", "expected"),
    [
        (
            "import sqlite3\n",
            [{"Target": "a", "Replacement": "pass\n"}],
            {"decision": "deny", "reason": _SQLITE_REASON},
        ),
        (
            "pass\n",
            [{"Target": "a", "Replacement": "import sqlite3\n"}],
            {"decision": "deny", "reason": _SQLITE_REASON},
        ),
        # Edits 가 null 이면 단일 편집이다.
        ("import sqlite3\n", None, {"decision": "deny", "reason": _SQLITE_REASON}),
        ("pass\n", None, {"decision": "allow"}),
    ],
    ids=["bad-replacement", "bad-edits", "null-edits-bad", "null-edits-benign"],
)
def test_edit_file_checks_replacement_and_edits_together(replacement, edits, expected):
    args = {"Path": "nuri/x.py", "Target": "t", "Replacement": replacement, "Edits": edits}
    assert evaluate_hook(_documented("edit_file", args), repo_root=REPO_ROOT) == expected


@pytest.mark.parametrize(
    "edits",
    [
        {"Target": "a", "Replacement": "import sqlite3\n"},
        "import sqlite3\n",
        {},
        "",
        False,
        ["import sqlite3\n"],
        [{"Target": "a", "Replacement": "pass\n"}, None],
        [{"Target": "a", "Replacement": ["import sqlite3\n"]}],
        [{"Target": "a", "Replacement": 0}],
    ],
    ids=["dict", "str", "empty-dict", "empty-str", "false", "str-entry", "null-entry", "list-text", "int-text"],
)
def test_edit_file_denies_malformed_edits(edits):
    res = evaluate_hook(_documented("edit_file", {"Path": "nuri/x.py", "Edits": edits}), repo_root=REPO_ROOT)
    assert res == {"decision": "deny", "reason": "Malformed edit_file Edits; tool call blocked."}


@pytest.mark.parametrize(
    "path", ["", ".env.new", str(REPO_ROOT.parent / "outside.py")], ids=["empty", "staged", "outside"]
)
@pytest.mark.parametrize("edits", ["bad", {}, [123]], ids=["str", "empty-dict", "int-entry"])
def test_edit_file_denies_malformed_edits_before_path_allows(edits, path):
    def decide(value: object) -> dict:
        return evaluate_hook(_documented("edit_file", {"Path": path, "Edits": value}), repo_root=REPO_ROOT)

    assert decide(edits) == {"decision": "deny", "reason": "Malformed edit_file Edits; tool call blocked."}
    # 형식이 맞거나 null 이면 이 경로들은 그대로 허용된다.
    assert decide([{"Target": "a", "Replacement": "pass\n"}]) == {"decision": "allow"}
    assert decide(None) == {"decision": "allow"}


@pytest.mark.parametrize("shell", _SHELLS)
def test_hook_command_denies_multiline_edits_end_to_end(shell, tmp_path):
    payload = _edits("nuri/x.py", "import os\n\nx = 1\n", "import json\nimport sqlite3\n")
    rc, out = _run_hook_command(payload, REPO_ROOT, _bin_dir(tmp_path, git=True), shell)
    assert (rc, out) == (0, {"decision": "deny", "reason": _SQLITE_REASON})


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
