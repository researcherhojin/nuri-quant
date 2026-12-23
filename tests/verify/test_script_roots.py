import os
import shutil
import subprocess
import sys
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
    (root / "data" / "portfolio.db").write_bytes(b"current")
    (backups / "portfolio_20260101_000000.db").write_bytes(b"older backup")
    (backups / "portfolio_20260102_000000.db").write_bytes(b"latest backup")
    return script


def _run_restore(script: Path | str, cwd: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if k != "CDPATH"}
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
    assert (data / "portfolio.db").read_bytes() == b"latest backup"
    assert [p.read_bytes() for p in (data / "backups").glob("pre_restore_*.db")] == [b"current"]
    assert not (root / "scripts" / "data").exists()


def _assert_untouched(root: Path) -> None:
    data = root / "data"
    assert (data / "portfolio.db").read_bytes() == b"current"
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
