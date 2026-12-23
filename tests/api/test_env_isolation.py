"""API defaults must survive local configuration during test collection."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("source", ["shell", "dotenv"])
def test_api_defaults_are_isolated(source: str, tmp_path: Path) -> None:
    local_config = {
        "API_AUTH_ENABLED": "true",
        "API_KEY": "dummy-api-key",
        "DASHBOARD_PASSWORD": "dummy-dashboard-password",
        "CORS_ORIGINS": "https://example.invalid",
    }
    env = {key: value for key, value in os.environ.items() if key not in local_config}
    dotenv_path = tmp_path / ".env"
    if source == "shell":
        env.update(local_config)
    else:
        dotenv_path.write_text(
            "".join(f"{key}={value}\n" for key, value in local_config.items()),
            encoding="utf-8",
        )

    code = """
import os
import sys
from unittest.mock import patch

with patch("dotenv.main.find_dotenv", return_value=sys.argv[1]):
    import tests.conftest
    from nuri.api import main, auth

assert auth._AUTH_ENABLED is False
assert auth._API_KEY == ""
assert os.environ["DASHBOARD_PASSWORD"] == ""
assert main._cors_origins == ["http://localhost:3000", "http://127.0.0.1:3000"]
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(dotenv_path)],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
