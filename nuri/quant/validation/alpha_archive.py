"""§3.11 최종 입력과 결과의 로컬 보관 및 읽기 전용 재생."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from nuri.core.db import get_db, provenance
from nuri.core.timezone import kst_now
from nuri.quant.validation.decision_alpha import _measure


def code_rev() -> str:
    """최종 판정의 리비전은 체크아웃에서 새로 확인하고 프로세스의 기존 기록과 대조한다."""
    root = Path(__file__).resolve().parents[3]
    git = ["git", "--no-optional-locks"]
    try:
        revision = subprocess.check_output(
            [*git, "rev-parse", "--verify", "HEAD^{commit}"], cwd=root, text=True, stderr=subprocess.DEVNULL, timeout=5
        ).strip()
        status = subprocess.check_output(
            [*git, "status", "--porcelain=v1", "--untracked-files=normal"],
            cwd=root,
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Cannot verify a clean Git revision for the final adjudication") from exc
    if status or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision):
        raise ValueError("A clean Git revision is required to freeze the final adjudication")
    resident = provenance.code_rev()
    if not resident or not revision.startswith(resident):
        raise ValueError("The running process revision differs from the verified checkout; restart before adjudication")
    return revision


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json_bytes(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(path: Path, value: dict) -> None:
    pending = path.with_suffix(".pending")
    with pending.open("wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(_json_bytes({"sha256": hashlib.sha256(_json_bytes(value)).hexdigest(), "value": value}))
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)
    _sync_directory(path.parent)


def _load(path: Path) -> tuple[dict, str]:
    envelope = json.loads(path.read_bytes())
    value = envelope["value"]
    digest = hashlib.sha256(_json_bytes(value)).hexdigest()
    if digest != envelope["sha256"]:
        raise ValueError(f"Adjudication checksum mismatch: {path.name}")
    return value, digest


def _capture(directory: Path, source: Path, criteria: dict, seed: int) -> None:
    revision = code_rev()
    with TemporaryDirectory(dir=directory.parent, prefix=".capture-") as staging:
        stage = Path(staging)
        snapshot = stage / "inputs.db"
        snapshot.touch(mode=0o600)
        with get_db(source, readonly=True) as live, get_db(snapshot) as copy:
            live.backup(copy)
            captured_at = kst_now().isoformat()
            copy.execute("PRAGMA journal_mode=DELETE")
            if copy.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
                raise ValueError("Adjudication snapshot failed SQLite integrity_check")
        with snapshot.open("rb") as stream:
            os.fsync(stream.fileno())
        _save(
            stage / "inputs.json",
            {
                "captured_at": captured_at,
                "code_rev": revision,
                "criteria": criteria,
                "seed": seed,
                "database_sha256": _digest(snapshot),
            },
        )
        stage.rename(directory)
        _sync_directory(directory.parent)


def _inputs(directory: Path) -> tuple[dict, str]:
    inputs, digest = _load(directory / "inputs.json")
    if (
        inputs["criteria"]["evaluation_date"] != directory.name
        or _digest(directory / "inputs.db") != inputs["database_sha256"]
    ):
        raise ValueError("Adjudication snapshot date or database checksum mismatch")
    return inputs, digest


def _calculate(directory: Path, inputs: dict) -> dict:
    criteria = inputs["criteria"]
    report = _measure(
        directory / "inputs.db", criteria, criteria["evaluation_date"], int(criteria["permutation_n"]), inputs["seed"]
    )
    return {
        **report,
        "report_scope": "production",
        "pre_evaluation": False,
        "archive_captured_at": inputs["captured_at"],
    }


def _result(directory: Path, inputs_digest: str) -> tuple[dict, str]:
    manifest, digest = _load(directory / "manifest.json")
    if manifest["inputs_sha256"] != inputs_digest:
        raise ValueError("Adjudication manifest refers to different inputs")
    return manifest["report"], digest


def _official_report(*, db_path: Path, criteria: dict, seed: int) -> dict:
    """호출자의 운영 원장·역할·판정일 검사를 통과한 최종 판정만 진입한다."""
    root = db_path.parent / "backups" / "adjudications"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = root / date.fromisoformat(criteria["evaluation_date"]).isoformat()
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not directory.exists():
            _capture(directory, db_path, criteria, seed)
        inputs, inputs_digest = _inputs(directory)
        manifest_path = directory / "manifest.json"
        if not manifest_path.exists():
            if code_rev() != inputs["code_rev"]:
                raise ValueError("Resume the incomplete adjudication at its captured code revision")
            result = _calculate(directory, inputs)
            if code_rev() != inputs["code_rev"]:
                raise ValueError("Checkout changed during the final adjudication")
            _save(manifest_path, {"inputs_sha256": inputs_digest, "report": result})
        report, digest = _result(directory, inputs_digest)
        return {**report, "archive_sha256": digest}


def verify_archive(directory: Path, expected_sha256: str | None = None) -> str:
    """보관한 스냅샷·설정·시드로 판정을 재계산해 최초 결과와 대조한다."""
    inputs, inputs_digest = _inputs(directory)
    recorded, digest = _result(directory, inputs_digest)
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Adjudication digest differs from the retained receipt")
    if _calculate(directory, inputs) != recorded:
        raise ValueError("Adjudication replay differs from the recorded result")
    return digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--expect-sha256", help="별도 보관한 최종 판정 영수증")
    args = parser.parse_args(argv)
    print(f"Verified adjudication SHA-256 {verify_archive(args.archive, args.expect_sha256)}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
