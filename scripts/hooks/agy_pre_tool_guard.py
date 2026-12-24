"""Antigravity PreToolUse checks for the workspace."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]

_GIT = r"\bgit(?:\s+-[Cc]\s+(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+))*\s+"
_DESTRUCTIVE_GIT_RE = re.compile(
    _GIT + r"(?:push\s+(?:[^\s;&|]+\s+)*(?:-f|--force|['\"]?\+[^\s;&|]+)"
    r"|reset\s+--hard"
    r"|clean\s+(?:-[^\s;&|]+\s+)*(?:--force|-[a-z]*f[a-z]*))(?=\s|$|[;&|])",
    re.IGNORECASE,
)
# 도구 이름 → (경로 키, 내용 키 | None). 현재 이름은 https://antigravity.google/docs/hooks 기준.
# matcher는 retired 이름을 현재 이름으로 바꾸지 않으므로 legacy 이름은 alias로만 남긴다.
_FILE_TOOLS: dict[str, tuple[str, str | None]] = {
    "read_file": ("Path", None),
    "write_file": ("Path", "Content"),
    "edit_file": ("Path", "Replacement"),
    "view_file": ("AbsolutePath", None),
    "write_to_file": ("TargetFile", "CodeContent"),
    "replace_file_content": ("TargetFile", "ReplacementContent"),
    "multi_replace_file_content": ("TargetFile", None),
}
_READ_TOOLS = frozenset({"read_file", "view_file"})
_PRIVACY_SCANNER = Path("scripts/verify/check_privacy_leak.py")


def _is_protected(path: Path) -> bool:
    return path == Path("config/portfolio.yaml") or (
        (path.name == ".env" or path.name.startswith(".env.")) and path.name != ".env.example"
    )


def _imports(content: str, module: str) -> bool:
    return (
        re.search(
            rf"(?:^|[;:])[ \t]*(?:from[ \t]+{module}(?:\.\w+)*[ \t]+import\b"
            rf"|import[ \t]+(?:[\w.]+(?:[ \t]+as[ \t]+\w+)?[ \t]*,[ \t]*)*{module}\b)",
            content,
            re.MULTILINE,
        )
        is not None
    )


def _deny(reason: str) -> dict[str, str]:
    return {"decision": "deny", "reason": reason}


def _allow() -> dict[str, str]:
    return {"decision": "allow"}


def _is_gitignored(file_path: Path, repo_root: Path) -> bool:
    try:
        res = subprocess.run(
            ["git", "check-ignore", "-q", "--", str(file_path)],
            cwd=str(repo_root),
            check=False,
            capture_output=True,
        )
        return res.returncode == 0
    except OSError:
        return False


def _check_privacy(content: str, repo_root: Path) -> str | None:
    script = repo_root / _PRIVACY_SCANNER
    try:
        res = subprocess.run(
            [sys.executable, str(script), "--stream", "--quiet"],
            input=content,
            text=True,
            capture_output=True,
            cwd=repo_root,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "Privacy check could not run."
    if res.returncode == 2:
        return "Privacy leak detected (STRATEGY §4.4.1)."
    if res.returncode:
        return "Privacy check could not run."
    return None


def evaluate_hook(payload: dict[str, Any], repo_root: Path = _REPO_ROOT) -> dict[str, str]:
    """Evaluate a PreToolUse payload and return an allow/deny decision."""
    tool_call = payload.get("toolCall") or {}
    name = tool_call.get("name", "")
    args = tool_call.get("args") or {}

    if name == "run_command":
        cmd = str(args.get("CommandLine") or "")
        if _DESTRUCTIVE_GIT_RE.search(cmd):
            return _deny("Destructive git command blocked (force push / hard reset / clean -f).")
        return _allow()

    if name in _FILE_TOOLS:
        path_key, content_key = _FILE_TOOLS[name]
        is_read = name in _READ_TOOLS
        # 여러 곳을 한 번에 고칠 때는 Replacement 대신 Edits: [{Target, Replacement}, ...] 로 온다 (#2301).
        # null 은 없는 것과 같다. 형식 오류는 경로와 무관하게 막으므로 아래의 어떤 allow 보다 먼저 본다.
        # 훅은 시스템 python3 (3.9 일 수 있다) 로 돈다 — isinstance 에 `str | None` 을 쓰면 TypeError 다.
        edits = args.get("Edits") if name == "edit_file" else None
        if edits is not None and (
            not isinstance(edits, list)
            or not all(
                isinstance(edit, dict) and isinstance(edit.get("Replacement"), (str, type(None))) for edit in edits
            )
        ):
            return _deny("Malformed edit_file Edits; tool call blocked.")
        raw_path = str(args.get(path_key) or "")
        if not raw_path:
            return _allow()

        repo_root = repo_root.resolve()
        target = repo_root / raw_path
        requested = Path(os.path.abspath(target))
        resolved = target.resolve()
        if not is_read and requested == resolved == repo_root / ".env.new" and _is_gitignored(resolved, repo_root):
            return _allow()

        for path in (requested, resolved):
            if path.is_relative_to(repo_root) and _is_protected(path.relative_to(repo_root)):
                return _deny(f"Protected file cannot be accessed directly: {path.relative_to(repo_root)}")

        if is_read or not resolved.is_relative_to(repo_root):
            return _allow()
        rel = resolved.relative_to(repo_root)
        rel_posix = rel.as_posix()

        if name == "multi_replace_file_content":
            content = "\n".join(chunk.get("ReplacementContent", "") for chunk in args.get("ReplacementChunks", []))
        elif edits is not None:
            content = "\n".join([str(args.get(content_key) or ""), *(edit.get("Replacement") or "" for edit in edits)])
        else:
            content = str(args.get(content_key) or "")
        if not content:
            return _allow()

        if rel_posix.startswith("nuri/") and rel_posix.endswith(".py"):
            if rel_posix != "nuri/core/db/connection.py" and _imports(content, "sqlite3"):
                return _deny("sqlite3 may only be imported in nuri/core/db/connection.py (AGENTS.md Rule #1).")
            if rel_posix != "nuri/llm/openai_client.py" and _imports(content, "openai"):
                return _deny("openai may only be imported in nuri/llm/openai_client.py (AGENTS.md Rule #6).")
            if rel_posix != "nuri/core/timezone.py" and "datetime.now(" in content:
                return _deny(
                    "Direct datetime.now() is forbidden in nuri/; use kst_now()/today_kst()/utc_now() (Rule #3)."
                )

        if rel != _PRIVACY_SCANNER and not _is_gitignored(resolved, repo_root):
            leak_reason = _check_privacy(content, repo_root)
            if leak_reason:
                return _deny(leak_reason)

    return _allow()


def main() -> int:
    # 워크스페이스 PreToolUse 훅은 non-zero exit·timeout·잘못된 JSON에서 fail open 한다.
    # matcher에 걸린 도구만 여기에 오므로 내부 오류는 exit 0 + deny 로 닫는다.
    try:
        decision = evaluate_hook(json.load(sys.stdin))
    except Exception as exc:  # noqa: BLE001 - 어떤 오류든 deny 로 닫는다
        decision = _deny(f"Guard error ({type(exc).__name__}); tool call blocked.")
    print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
