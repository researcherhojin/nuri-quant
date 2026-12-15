"""httpx 요청 줄의 웹훅 URL 이 INFO 로그에 남지 않음 (#2190).

httpx 는 요청마다 INFO 로 전체 URL 을 기록한다. 웹훅 URL 경로에는 토큰이 들어가므로,
root 를 INFO 로 두는 진입점(scheduler · API · Discord bot)은 httpx/httpcore 로거를
WARNING 으로 올려야 한다. 설정 호출을 빼면 아래 회귀 테스트가 FAIL 한다.
"""

from __future__ import annotations

import logging
import subprocess
import sys

import httpx
import pytest

from nuri.core.log_hygiene import HTTP_CLIENT_LOGGERS

# 실제 값이 아닌 테스트용 웹훅 형태 URL
_WEBHOOK_URL = "https://discord.com/api/webhooks/123456789012345678/test-token-not-real"
_TOKEN_PATH = "webhooks/123456789012345678/test-token-not-real"


@pytest.fixture
def reset_http_loggers():
    """테스트 전 레벨을 NOTSET 으로 비우고, 끝나면 원래 레벨로 되돌린다."""
    saved = {name: logging.getLogger(name).level for name in HTTP_CLIENT_LOGGERS}
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


def _post_webhook() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(204))
    with httpx.Client(transport=transport) as client:
        client.post(_WEBHOOK_URL, json={"content": "x"})


def _logged_text(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


class TestWebhookUrlStaysOutOfInfoLogs:
    def test_unconfigured_httpx_logs_the_token_path(self, reset_http_loggers, caplog):
        """대조군: 설정이 없으면 httpx 가 토큰 경로를 INFO 로 남긴다 (테스트 민감도 확인)."""
        caplog.set_level(logging.INFO)
        _post_webhook()
        assert _TOKEN_PATH in _logged_text(caplog)

    def test_scheduler_logging_setup_drops_the_token_path(self, reset_http_loggers, caplog, monkeypatch):
        monkeypatch.setenv("NURI_SCHEDULER_LOG_DISABLE_FILE", "1")
        from nuri.scheduler import _configure_logging

        _configure_logging()
        caplog.set_level(logging.INFO)
        _post_webhook()

        assert _TOKEN_PATH not in _logged_text(caplog)
        for name in HTTP_CLIENT_LOGGERS:
            assert logging.getLogger(name).level == logging.WARNING

    def test_discord_bot_entry_point_quiets_http_loggers(self, reset_http_loggers, caplog, monkeypatch):
        monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
        from nuri.agents.discord.bot import main

        assert main([]) == 2  # 토큰이 없으면 연결 전에 종료
        caplog.set_level(logging.INFO)
        _post_webhook()

        assert _TOKEN_PATH not in _logged_text(caplog)

    def test_api_import_quiets_http_loggers(self):
        """API 는 import 시점에 설정한다 — 깨끗한 인터프리터에서 import 해 확인."""
        code = (
            "import logging, nuri.api.main; "
            f"print(','.join(str(logging.getLogger(n).level) for n in {HTTP_CLIENT_LOGGERS!r}))"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True)
        levels = result.stdout.strip().splitlines()[-1].split(",")
        assert levels == [str(logging.WARNING)] * len(HTTP_CLIENT_LOGGERS)
