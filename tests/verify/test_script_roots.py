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


def test_restore_reads_and_writes_repository_data_dir(tmp_path: Path) -> None:
    """restore.sh 는 저장소 루트의 data/ 에서 백업을 읽고 DB 를 쓴다.

    저장소 안의 스크립트를 실행하면 실제 DB 를 덮어쓸 수 있으므로, 같은 깊이의
    임시 트리에 복사한 사본만 실행한다.
    """
    repo = tmp_path / "repo"
    script = repo / "scripts" / "db" / "restore.sh"
    script.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "db" / "restore.sh", script)

    backups = repo / "data" / "backups"
    backups.mkdir(parents=True)
    db_file = repo / "data" / "portfolio.db"
    db_file.write_bytes(b"current")
    (backups / "portfolio_20260101_000000.db").write_bytes(b"older backup")
    (backups / "portfolio_20260102_000000.db").write_bytes(b"latest backup")

    result = subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert db_file.read_bytes() == b"latest backup"
    assert [p.read_bytes() for p in backups.glob("pre_restore_*.db")] == [b"current"]
    assert not (repo / "scripts" / "data").exists()
