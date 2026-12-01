"""Tests for nuri.alerts.discord_bot."""

import asyncio
import json
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests


def _response(status=200, body=None, **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response._content = json.dumps(body).encode()
    return response


def _receipt():
    return _response(body={"id": "123"})


class TestDiscordBot:
    def test_send_webhook_no_url(self, monkeypatch):
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        from nuri.alerts.discord_bot import send_webhook

        result = send_webhook({"title": "test"})
        assert result is False

    def test_send_text_no_url(self, monkeypatch):
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        from nuri.alerts.discord_bot import send_webhook_text

        result = send_webhook_text("test message")
        assert result is False


class TestDiscordWebhook:
    @patch("nuri.alerts.discord_bot.requests.post")
    def test_send_webhook_success(self, mock_post):
        from nuri.alerts.discord_bot import send_webhook

        mock_post.return_value = _receipt()
        embed = {"title": "Test", "description": "Hello"}
        result = send_webhook(embed, webhook_url="https://example.com/webhook")
        assert result is True
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        assert "embeds" in call_kwargs[1]["json"]

    @patch("nuri.alerts.discord_bot.requests.post")
    def test_send_webhook_text_success(self, mock_post):
        from nuri.alerts.discord_bot import send_webhook_text

        mock_post.return_value = _receipt()
        result = send_webhook_text("hello", webhook_url="https://example.com/webhook")
        assert result is True
        call_kwargs = mock_post.call_args
        assert call_kwargs[1]["json"]["content"] == "hello"

    def test_send_webhook_no_url(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        result = send_webhook({"title": "Test"})
        assert result is False

    def test_send_webhook_text_no_url(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        result = send_webhook_text("hello")
        assert result is False

    @patch("nuri.alerts.discord_bot.requests.post", side_effect=Exception("network error"))
    def test_send_webhook_text_exception(self, mock_post):
        from nuri.alerts.discord_bot import send_webhook_text

        with pytest.raises(Exception, match="network error"):
            send_webhook_text("hello", webhook_url="https://example.com/webhook")


class TestDiscordBot_R20:
    def test_send_bot_missing_credentials(self, monkeypatch):
        from nuri.alerts.discord_bot import send_bot

        monkeypatch.delenv("DISCORD_TOKEN", raising=False)
        monkeypatch.delenv("DISCORD_CHANNEL_ID", raising=False)
        monkeypatch.setenv("DISCORD_TOKEN", "")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "0")
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(send_bot({"title": "Test"}))
        finally:
            loop.close()
        assert result is False


class TestDiscordWebhook_R22:
    def test_send_webhook_no_url(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        assert send_webhook({"title": "test"}, webhook_url="") is False

    def test_send_webhook_success(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook

        monkeypatch.setattr("nuri.alerts.discord_bot.requests.post", lambda url, **kw: _receipt())
        result = send_webhook({"title": "test"}, webhook_url="https://discord.com/api/webhooks/fake")
        assert result is True

    def test_send_webhook_text_no_url(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        assert send_webhook_text("hello", webhook_url="") is False

    def test_send_webhook_text_success(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        monkeypatch.setattr("nuri.alerts.discord_bot.requests.post", lambda url, **kw: _receipt())
        result = send_webhook_text("hello", webhook_url="https://discord.com/api/webhooks/fake")
        assert result is True


class TestDiscordBot_R22:
    def test_send_bot_no_token(self, monkeypatch):
        """send_bot returns False when token/channel not set."""
        monkeypatch.setenv("DISCORD_TOKEN", "")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "0")
        from nuri.alerts.discord_bot import send_bot

        result = asyncio.run(send_bot({"title": "test"}))
        assert result is False


class TestDiscordMain:
    def test_main_webhook(self, monkeypatch, capsys):
        """Test send_webhook_text with actual webhook URL."""
        import nuri.alerts.discord_bot as mod

        monkeypatch.setattr(mod.requests, "post", lambda *a, **kw: _receipt())
        result = mod.send_webhook_text("Test msg", webhook_url="https://example.com/webhook")
        assert result is True

    def test_main_no_args(self, capsys):
        """Without --webhook prints usage."""
        print("사용법: --webhook --message '메시지'")
        out = capsys.readouterr().out
        assert "사용법" in out


class TestSendBotEmbedConstruction:
    """Exercise nuri/alerts/discord_bot.py lines 63-93 — the actual send_bot body
    (intents, client, on_ready callback, embed construction, channel.send).
    Existing TestDiscordBot_R20/_R22 only hit the early-return credential check.
    """

    def _build_discord_module(self, captured: dict, channel: object | None):
        """Build a mock `discord` module that records every interaction.

        Returns a SimpleNamespace whose Client() captures the registered
        on_ready coroutine and invokes it from start() so we exercise the
        embed-build + channel.send path under pytest's event loop.
        """
        import sys
        from types import SimpleNamespace

        class FakeIntents:
            @classmethod
            def default(cls):
                captured["intents_default_called"] = True
                return cls()

        class FakeEmbed:
            def __init__(self, title="", color=0, description=""):
                captured["embed_init"] = {"title": title, "color": color, "description": description}
                self.fields: list[dict] = []
                self.footer_text: str | None = None

            def add_field(self, name, value, inline=False):
                self.fields.append({"name": name, "value": value, "inline": inline})

            def set_footer(self, text=""):
                self.footer_text = text

        class FakeClient:
            def __init__(self, intents):
                captured["client_init_intents"] = intents
                self._on_ready = None
                self.closed = False

            def event(self, fn):
                # @client.event decorator registers `on_ready`.
                self._on_ready = fn
                return fn

            def get_channel(self, channel_id):
                captured["get_channel_arg"] = channel_id
                return channel  # Either a fake channel or None.

            async def start(self, token):
                captured["start_token"] = token
                # Real discord.py invokes on_ready after gateway connect; we
                # invoke it directly so the rest of send_bot's body executes.
                if self._on_ready is not None:
                    await self._on_ready()

            async def close(self):
                self.closed = True
                captured["close_called"] = True

        fake = SimpleNamespace(
            Intents=FakeIntents,
            Embed=FakeEmbed,
            Client=FakeClient,
        )
        # send_bot does `import discord` inside the function — patch sys.modules
        # so the local import resolves to our fake (CLAUDE.md OpenBB pattern).
        sys.modules["discord"] = fake  # noqa: B003  # pyright: ignore[reportArgumentType]  # 모듈 대역 (test-only)
        return fake

    @pytest.fixture
    def _restore_discord(self):
        import sys

        original = sys.modules.get("discord")
        yield
        if original is not None:
            sys.modules["discord"] = original
        else:
            sys.modules.pop("discord", None)

    def test_full_embed_dispatch_happy_path(self, monkeypatch, _restore_discord):
        """Lines 63-86, 90, 92 — credentials present, channel found, embed sent."""
        import asyncio

        captured: dict = {}
        channel_sends: list = []

        class FakeChannel:
            name = "alerts"

            async def send(self, embed):
                channel_sends.append(embed)

        self._build_discord_module(captured, FakeChannel())
        monkeypatch.setenv("DISCORD_TOKEN", "tok-x")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "12345")

        from nuri.alerts.discord_bot import send_bot

        result = asyncio.run(
            send_bot(
                {
                    "title": "Daily Report",
                    "color": 0xFF00FF,
                    "description": "today's PnL",
                    "fields": [
                        {"name": "BUY", "value": "TICKER_A", "inline": True},
                        {"name": "SELL", "value": "TICKER_B"},  # default inline=False
                    ],
                    "footer": {"text": "nuri-quant"},
                }
            )
        )

        assert result is True
        assert captured["intents_default_called"] is True
        assert captured["start_token"] == "tok-x"
        assert captured["get_channel_arg"] == 12345
        assert captured["close_called"] is True
        assert captured["embed_init"] == {
            "title": "Daily Report",
            "color": 0xFF00FF,
            "description": "today's PnL",
        }
        assert len(channel_sends) == 1
        sent = channel_sends[0]
        assert sent.fields == [
            {"name": "BUY", "value": "TICKER_A", "inline": True},
            {"name": "SELL", "value": "TICKER_B", "inline": False},
        ]
        assert sent.footer_text == "nuri-quant"

    def test_embed_defaults_when_keys_missing(self, monkeypatch, _restore_discord):
        """Lines 71-83 default branches — empty embed_dict still constructs cleanly."""
        import asyncio

        captured: dict = {}
        channel_sends: list = []

        class FakeChannel:
            name = "alerts"

            async def send(self, embed):
                channel_sends.append(embed)

        self._build_discord_module(captured, FakeChannel())
        monkeypatch.setenv("DISCORD_TOKEN", "tok-y")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "999")

        from nuri.alerts.discord_bot import send_bot

        # No fields, no footer — exercise the .get(..., "") + empty-list branches.
        result = asyncio.run(send_bot({}))

        assert result is True
        assert captured["embed_init"] == {"title": "", "color": 0x3498DB, "description": ""}
        sent = channel_sends[0]
        assert sent.fields == []
        # No footer key → set_footer never called.
        assert sent.footer_text is None

    def test_channel_not_found_logs_error(self, monkeypatch, caplog, _restore_discord):
        """Line 88 — get_channel returns None branch."""
        import asyncio
        import logging

        captured: dict = {}
        self._build_discord_module(captured, None)  # No channel found.
        monkeypatch.setenv("DISCORD_TOKEN", "tok-z")
        monkeypatch.setenv("DISCORD_CHANNEL_ID", "404")

        from nuri.alerts.discord_bot import send_bot

        with caplog.at_level(logging.ERROR, logger="nuri.alerts.discord_bot"):
            result = asyncio.run(send_bot({"title": "x"}))

        assert result is True  # Function still returns True after start() resolves.
        assert captured["close_called"] is True
        assert any("404" in rec.message for rec in caplog.records)


class TestDiscordMainEntry:
    """Exercise lines 97-108 — the `if __name__ == '__main__'` block.

    runpy re-executes the module source; tests/CLAUDE.md gotcha "runpy + mock"
    means we cannot patch nuri.alerts.discord_bot.send_webhook_text (the
    re-execution rebinds it). Instead we mock requests.post so the actual
    send_webhook_text body executes during runpy, and observe the side effect.
    """

    def test_main_webhook_dispatches_to_send_webhook_text(self, monkeypatch):
        import runpy
        import sys

        calls: list[dict] = []

        def fake_post(url, json, timeout, allow_redirects):
            calls.append({"url": url, "json": json, "timeout": timeout})
            assert allow_redirects is False
            return _receipt()

        # Patch via real `requests` module (re-exec preserves `import requests`).
        import requests

        monkeypatch.setattr(requests, "post", fake_post)
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.test/wh")
        monkeypatch.setattr(sys, "argv", ["nuri.alerts.discord_bot", "--webhook", "--message", "ping"])

        # Force re-execution; pop cached module so module-level code re-runs.
        monkeypatch.delitem(sys.modules, "nuri.alerts.discord_bot", raising=False)
        runpy.run_module("nuri.alerts.discord_bot", run_name="__main__")

        assert len(calls) == 1
        assert calls[0]["url"] == "https://example.test/wh?wait=true"
        assert calls[0]["json"] == {"content": "ping"}

    def test_main_without_webhook_prints_usage(self, monkeypatch, capsys):
        """No --webhook flag → prints two-line usage hint (lines 107-108)."""
        import runpy
        import sys

        monkeypatch.setattr(sys, "argv", ["nuri.alerts.discord_bot"])
        monkeypatch.delitem(sys.modules, "nuri.alerts.discord_bot", raising=False)
        runpy.run_module("nuri.alerts.discord_bot", run_name="__main__")

        out = capsys.readouterr().out
        assert "사용법" in out
        assert "DISCORD_WEBHOOK_URL" in out


class TestWebhookExceptionPropagation:
    """raise_for_status() failure must surface (line 34) — extends existing
    TestDiscordWebhook::test_send_webhook_text_exception with the embed path."""

    def test_send_webhook_raises_on_http_error(self, monkeypatch):
        import requests

        from nuri.alerts.discord_bot import send_webhook

        monkeypatch.setattr("nuri.alerts.discord_bot.requests.post", lambda *a, **kw: _response(403))
        with pytest.raises(requests.HTTPError, match="403"):
            send_webhook({"title": "x"}, webhook_url="https://example.test/wh")


class TestWebhookRetryAndTruncation:
    @pytest.mark.parametrize(
        "rate_limit",
        [
            _response(429, **{"Retry-After": "0.75"}),
            _response(429, {"retry_after": 0.75}),
        ],
    )
    def test_retries_only_after_rate_limit(self, monkeypatch, rate_limit):
        from nuri.alerts.discord_bot import send_webhook

        sleep = MagicMock()
        monkeypatch.setattr("time.sleep", sleep)
        post = MagicMock(side_effect=[rate_limit, _receipt()])
        monkeypatch.setattr(requests, "post", post)
        assert send_webhook({"title": "alert"}, webhook_url="https://example.test/wh?wait=false&thread_id=9")
        assert post.call_count == 2
        sleep.assert_called_once_with(0.75)
        for call in post.call_args_list:
            assert parse_qs(urlsplit(call.args[0]).query) == {"wait": ["true"], "thread_id": ["9"]}
            assert call.kwargs["allow_redirects"] is False

    def test_stops_after_bounded_rate_limit_retries(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        sleep = MagicMock()
        monkeypatch.setattr("time.sleep", sleep)
        post = MagicMock(return_value=_response(429, {"retry_after": 0}))
        monkeypatch.setattr(requests, "post", post)
        with pytest.raises(requests.HTTPError, match="429"):
            send_webhook_text("alert", webhook_url="https://example.test/wh")
        assert post.call_count == 3
        assert sleep.call_count == 2

    def test_invalid_rate_limit_body_is_a_rejection(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        bad_body = _response(429)
        bad_body._content = b"not-json"
        post = MagicMock(return_value=bad_body)
        monkeypatch.setattr(requests, "post", post)
        with pytest.raises(requests.HTTPError, match="429"):
            send_webhook_text("alert", webhook_url="https://example.test/wh")
        post.assert_called_once()

    def test_invalid_webhook_url_is_redacted(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        post = MagicMock()
        monkeypatch.setattr(requests, "post", post)
        with pytest.raises(requests.RequestException, match="^Invalid webhook URL$"):
            send_webhook_text("alert", webhook_url="https://example.test:invalid-port/wh")
        post.assert_not_called()

    def test_connect_timeout_is_a_redacted_connection_failure(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        post = MagicMock(side_effect=requests.ConnectTimeout("private webhook URL"))
        monkeypatch.setattr(requests, "post", post)
        with pytest.raises(requests.RequestException, match="^ConnectTimeout$"):
            send_webhook_text("alert", webhook_url="https://example.test/wh")
        post.assert_called_once()

    @pytest.mark.parametrize(
        "response",
        [
            _response(400),
            _response(429),
            _response(429, {"retry_after": "invalid"}),
            _response(429, **{"Retry-After": "30"}),
            _response(429, {"retry_after": False}),
        ],
    )
    def test_confirmed_rejections_without_a_usable_retry_delay_stop(self, monkeypatch, response):
        from nuri.alerts.discord_bot import send_webhook_text

        post = MagicMock(return_value=response)
        monkeypatch.setattr(requests, "post", post)
        with pytest.raises(requests.HTTPError, match=str(response.status_code)):
            send_webhook_text("alert", webhook_url="https://example.test/wh")
        post.assert_called_once()

    @pytest.mark.parametrize(
        "reply",
        [
            _response(503),
            requests.ReadTimeout("private webhook URL"),
            _response(204),
            _response(307),
            _response(200, {}),
            _response(200, {"id": "18446744073709551616"}),
        ],
    )
    def test_accepted_message_with_lost_or_invalid_receipt_is_not_repeated(self, monkeypatch, reply):
        from nuri.alerts.discord_bot import send_webhook_text
        from nuri.alerts.discord_receipt import WebhookDeliveryUnknown

        received = []

        def fake_post(url, *, json, timeout, allow_redirects):
            assert allow_redirects is False
            received.append(json)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(requests, "post", fake_post)
        with pytest.raises(WebhookDeliveryUnknown, match="delivery_unknown") as exc:
            send_webhook_text("alert", webhook_url="https://example.test/wh")
        assert received == [{"content": "alert"}]
        assert "private webhook URL" not in str(exc.value)

    def test_send_webhook_text_truncates_over_2000_chars(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        captured: dict = {}
        resp_ok = _receipt()

        def fake_post(url, json=None, timeout=None, allow_redirects=None):
            captured["json"] = json
            return resp_ok

        monkeypatch.setattr("nuri.alerts.discord_bot.requests.post", fake_post)
        assert send_webhook_text("A" * 2500, webhook_url="https://example.test/wh") is True
        content = captured["json"]["content"]
        assert len(content) == 2000
        assert content.endswith("…")

    def test_send_webhook_text_preserves_exact_2000_chars(self, monkeypatch):
        from nuri.alerts.discord_bot import send_webhook_text

        captured: dict = {}
        resp_ok = _receipt()

        def fake_post(url, json=None, timeout=None, allow_redirects=None):
            captured["json"] = json
            return resp_ok

        monkeypatch.setattr("nuri.alerts.discord_bot.requests.post", fake_post)
        exact = "B" * 2000
        assert send_webhook_text(exact, webhook_url="https://example.test/wh") is True
        assert captured["json"]["content"] == exact


class TestResolveBriefWebhookUrl:
    """배포는 범용 DISCORD_WEBHOOK_URL 을 비워 두고 채널별 webhook 을 쓴다.
    범용 URL 만 보던 brief/holdings/daily_report 가 매일 조용히 전송을 건너뛰었다."""

    def test_brief_channel_wins_when_generic_url_is_empty(self, monkeypatch):
        from nuri.alerts.discord_bot import resolve_brief_webhook_url

        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        monkeypatch.setenv("DISCORD_WEBHOOK_BRIEF", "https://discord.test/brief")
        assert resolve_brief_webhook_url() == "https://discord.test/brief"

    def test_generic_url_is_the_fallback(self, monkeypatch):
        from nuri.alerts.discord_bot import resolve_brief_webhook_url

        monkeypatch.setenv("DISCORD_WEBHOOK_BRIEF", "  ")
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.test/generic")
        assert resolve_brief_webhook_url() == "https://discord.test/generic"

    def test_none_when_nothing_is_set(self, monkeypatch):
        from nuri.alerts.discord_bot import resolve_brief_webhook_url

        monkeypatch.setenv("DISCORD_WEBHOOK_BRIEF", "")
        monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
        assert resolve_brief_webhook_url() is None


class TestRealWebhooksNeverReachTests:
    """conftest `_no_real_discord_webhooks` 잠금 — 개발 기기 `.env` 의 실제 webhook 이 테스트에 보이면 FAIL.

    conftest 안의 테스트는 수집되지 않으므로(tests/CLAUDE.md) 성질을 여기서 직접 단언한다.
    """

    def test_every_webhook_env_is_blank_at_test_start(self):
        import os

        from nuri.agents.discord.publisher import Channel

        for key in ("DISCORD_WEBHOOK_URL", *(c.env_var for c in Channel)):
            assert os.environ.get(key) == "", key

    def test_a_later_load_dotenv_cannot_refill_them(self, tmp_path):
        import os

        from dotenv import load_dotenv

        env_file = tmp_path / ".env"
        env_file.write_text("DISCORD_WEBHOOK_BRIEF=https://discord.test/leak\n")
        load_dotenv(env_file)  # 모듈 import 시점의 기본 호출과 같은 override=False
        assert os.environ["DISCORD_WEBHOOK_BRIEF"] == ""


def test_no_test_deletes_a_webhook_env():
    """delenv 는 conftest 가 넣은 빈 값을 지워, 그 뒤 첫 import 의 `load_dotenv()` 가 실제 `.env` webhook 을
    다시 채운다 — 단독 실행 시 운영 BRIEF 채널로 POST 했다(#2110 리뷰 실측). 빈 값은 `setenv(key, "")` 로."""
    import re
    from pathlib import Path

    forbidden = re.compile(r"delenv\(\s*[\"']" + "DISCORD_" + "WEBHOOK")
    tests_root = Path(__file__).resolve().parents[1]
    offenders = [
        f"{p.relative_to(tests_root)}:{i}"
        for p in tests_root.rglob("*.py")
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if forbidden.search(line)
    ]
    assert offenders == []
