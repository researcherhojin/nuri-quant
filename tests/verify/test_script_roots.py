# cspell:words rootpage NOTADB
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from scripts.doc import validate_portfolio
from scripts.episodes import e3_amplifier_paired_replay, e3_amplifier_stage0_audit
from scripts.verify import check_drift, gate_check

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_check_drift_uses_repository_root() -> None:
    assert check_drift.ROOT == REPO_ROOT
    assert (check_drift.ROOT / "pyproject.toml").is_file()
    assert (check_drift.ROOT / "nuri").is_dir()


def test_check_drift_lists_tracked_files_outside_scripts() -> None:
    tracked = set(check_drift.list_committed_files())
    assert {
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "nuri" / "__init__.py",
        REPO_ROOT / "tests" / "conftest.py",
    } <= tracked


def test_gate_check_uses_repository_root() -> None:
    assert gate_check.ROOT == REPO_ROOT


def test_gate_check_prints_usage_outside_repository(tmp_path: Path) -> None:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, gate_check.__file__],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "ModuleNotFoundError" not in result.stderr, result.stderr
    assert "Usage: python scripts/verify/gate_check.py <phase>" in result.stdout
    assert result.returncode == 1


@pytest.mark.parametrize(
    "root",
    [
        pytest.param(validate_portfolio.ROOT, id="validate_portfolio"),
        pytest.param(e3_amplifier_paired_replay.PROJECT_ROOT, id="e3_paired_replay"),
        pytest.param(e3_amplifier_stage0_audit.PROJECT_ROOT, id="e3_stage0_audit"),
    ],
)
def test_nested_script_uses_repository_root(root: Path) -> None:
    assert root == REPO_ROOT
    assert (root / "pyproject.toml").is_file()
    assert (root / "nuri").is_dir()


def test_validate_portfolio_default_config_is_in_repository_config() -> None:
    # portfolio.yaml 은 gitignore 대상이라 존재 여부가 아니라 경로만 본다.
    assert validate_portfolio.DEFAULT_CONFIG == REPO_ROOT / "config" / "portfolio.yaml"


def _make_restore_tree(root: Path, *, markers: bool = True) -> Path:
    """restore.sh 사본과 가짜 DB/백업이 든 임시 트리를 만들고 사본 경로를 돌려준다.

    저장소 안의 스크립트를 실행하면 실제 DB 를 덮어쓸 수 있으므로, 같은 깊이의
    임시 트리에 복사한 사본만 실행한다.
    """
    script = root / "scripts" / "db" / "restore.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "db" / "restore.sh", script)
    if markers:
        (root / "pyproject.toml").touch()
        (root / "nuri").mkdir()

    backups = root / "data" / "backups"
    backups.mkdir(parents=True)
    _seed_db(root / "data" / "portfolio.db", "current")
    _seed_db(backups / "portfolio_20260101_000000.db", "older backup")
    _seed_db(backups / "portfolio_20260102_000000.db", "latest backup")
    return script


def _seed_db(db: Path, value: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE entries (value TEXT)")
        conn.execute("INSERT INTO entries VALUES (?)", (value,))


def _db_values(db: Path) -> list[str]:
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return [value for (value,) in conn.execute("SELECT value FROM entries ORDER BY rowid")]


def _run_restore(script: Path | str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k not in {"CDPATH", "NURI_DB_PATH"}}
    return subprocess.run(
        ["bash", str(script)],
        cwd=cwd,
        env=base | env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _assert_restored(root: Path) -> None:
    data = root / "data"
    assert _db_values(data / "portfolio.db") == ["latest backup"]
    assert [_db_values(p) for p in (data / "backups").glob("pre_restore_*.db")] == [["current"]]
    assert not (root / "scripts" / "data").exists()


def _assert_untouched(root: Path) -> None:
    data = root / "data"
    assert _db_values(data / "portfolio.db") == ["current"]
    assert not list((data / "backups").glob("pre_restore_*.db"))


def test_restore_reads_and_writes_repository_data_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    result = _run_restore(_make_restore_tree(repo), tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_restored(repo)


def test_restore_ignores_cdpath_for_relative_invocation(tmp_path: Path) -> None:
    # CDPATH 가 있으면 cd 가 경로를 stdout 에 찍어 명령 치환 결과가 두 줄이 된다.
    repo = tmp_path / "repo"
    _make_restore_tree(repo)
    result = _run_restore("scripts/db/restore.sh", repo, CDPATH=".")
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_restored(repo)


def test_restore_through_symlink_uses_real_script_root(tmp_path: Path) -> None:
    # 링크 쪽 트리도 표식과 DB 를 갖춰, 링크 위치 기준이면 그 DB 가 덮어써진다.
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    decoy = tmp_path / "decoy"
    link = _make_restore_tree(decoy)
    link.unlink()
    # 상대 링크 → 절대 링크 → 실제 파일
    (link.parent / "hop.sh").symlink_to(script)
    link.symlink_to("hop.sh")

    result = _run_restore("scripts/db/restore.sh", decoy, CDPATH=".")
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_restored(repo)
    _assert_untouched(decoy)


@pytest.mark.parametrize("present", [None, "pyproject.toml", "nuri"])
def test_restore_refuses_root_without_repository_markers(tmp_path: Path, present: str | None) -> None:
    root = tmp_path / "elsewhere"
    script = _make_restore_tree(root, markers=False)
    if present == "pyproject.toml":
        (root / present).touch()
    elif present == "nuri":
        (root / present).mkdir()

    result = _run_restore(script, tmp_path)
    assert result.returncode == 1
    assert "저장소 루트" in result.stderr
    _assert_untouched(root)


def test_restore_preserves_committed_wal_in_pre_restore_snapshot(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    db = repo / "data" / "portfolio.db"
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
conn.execute("PRAGMA wal_autocheckpoint=0")
conn.execute("INSERT INTO entries VALUES ('committed in WAL')")
conn.commit()
os._exit(0)
""",
            str(db),
        ],
        check=True,
        timeout=30,
    )
    wal, shm = (db.with_suffix(f".db-{suffix}") for suffix in ("wal", "shm"))
    assert wal.stat().st_size > 0
    assert shm.is_file()

    result = _run_restore(script, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    (snapshot,) = (db.parent / "backups").glob("pre_restore_*.db")
    assert _db_values(snapshot) == ["current", "committed in WAL"]
    assert not wal.exists()
    assert not shm.exists()
    assert _db_values(db) == ["latest backup"]


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_restore_respects_db_path(tmp_path: Path, relative: bool) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    target = repo / "data" / "custom db.db"
    override = target.relative_to(repo) if relative else target

    result = _run_restore(script, tmp_path, NURI_DB_PATH=str(override))

    assert result.returncode == 0, result.stdout + result.stderr
    assert _db_values(repo / "data" / "portfolio.db") == ["current"]
    assert _db_values(target) == ["latest backup"]


def test_restore_refuses_an_open_wal_database(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    db = repo / "data" / "portfolio.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO entries VALUES ('committed in WAL')")
        conn.commit()
        result = _run_restore(script, tmp_path)
        assert result.returncode == 1
        assert "locked" in result.stderr
        assert conn.execute("SELECT value FROM entries ORDER BY rowid").fetchall() == [
            ("current",),
            ("committed in WAL",),
        ]
    assert not list((db.parent / "backups").glob("pre_restore_*.db"))
    assert not list(db.parent.glob(".restore_corrupt_*"))


@pytest.mark.parametrize("damage", ["header", "page", "locked-page"])
def test_restore_quarantines_corrupt_target(tmp_path: Path, damage: str) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    db = repo / "data" / "portfolio.db"
    with closing(sqlite3.connect(db)) as conn:
        root_page = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='entries'").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    offset = 0 if damage == "header" else (root_page - 1) * page_size
    with db.open("r+b") as stream:
        stream.seek(offset)
        stream.write(b"damaged")
    original = db.read_bytes()
    with closing(sqlite3.connect(db)) as conn, pytest.raises(sqlite3.DatabaseError) as error:
        conn.execute("SELECT * FROM entries").fetchall()
    assert error.value.sqlite_errorcode == (sqlite3.SQLITE_NOTADB if damage == "header" else sqlite3.SQLITE_CORRUPT)

    suffixes = ("wal", "shm") if damage == "locked-page" else ("wal", "shm", "journal")
    sidecars = {db.with_name(f"{db.name}-{suffix}"): suffix.encode() for suffix in suffixes}
    for path, data in sidecars.items():
        path.write_bytes(data)

    if damage == "locked-page":
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            conn.execute("SELECT name FROM sqlite_schema").fetchall()
            result = _run_restore(script, tmp_path)
        assert result.returncode == 1
        assert "locked" in result.stderr
        assert not list(db.parent.glob(".restore_corrupt_*"))
        assert db.read_bytes() == original
        assert all(path.exists() for path in sidecars)
        return

    result = _run_restore(script, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "대상 DB 손상" in result.stderr
    (saved,) = db.parent.glob(".restore_corrupt_*")
    assert (saved / db.name).read_bytes() == original
    for path, data in sidecars.items():
        assert (saved / path.name).read_bytes() == data
        assert not path.exists()
    assert _db_values(db) == ["latest backup"]


def test_restore_refuses_orphan_rollback_journal(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    target = repo / "data" / "missing.db"
    journal = target.with_suffix(".db-journal")
    journal.write_bytes(b"old journal")

    result = _run_restore(script, tmp_path, NURI_DB_PATH=str(target))

    assert result.returncode == 1
    assert "사이드카" in result.stderr
    assert not target.exists()
    assert journal.read_bytes() == b"old journal"


def test_restore_refuses_corrupt_backup_before_touching_target(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    backup = repo / "data" / "backups" / "portfolio_20260102_000000.db"
    backup.write_bytes(b"not a database")

    result = _run_restore(script, tmp_path)

    assert result.returncode == 1
    assert "선택한 백업 파일 integrity_check" in result.stderr
    _assert_untouched(repo)


@pytest.mark.parametrize("matches", [True, False], ids=["matches", "other-file"])
def test_restore_checksum_covers_selected_backup(tmp_path: Path, matches: bool) -> None:
    repo = tmp_path / "repo"
    script = _make_restore_tree(repo)
    backups = repo / "data" / "backups"
    selected = backups / "portfolio_20260102_000000.db"
    digest_source = selected if matches else backups / "portfolio_20260101_000000.db"
    digest = hashlib.sha256(digest_source.read_bytes()).hexdigest()
    selected.with_suffix(".db.sha256").write_text(f"{digest}  {digest_source}\n", encoding="utf-8")

    result = _run_restore(script, tmp_path)

    if matches:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Checksum 검증 통과" in result.stdout
        _assert_restored(repo)
    else:
        assert result.returncode == 1
        assert "Checksum 불일치" in result.stderr
        _assert_untouched(repo)
