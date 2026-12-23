import os
import subprocess
import sys
from pathlib import Path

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
