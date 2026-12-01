"""ChannelDispatcher actor 테스트 (Codex Round 6, single-writer Discord).

검증:
- channel 검증 (invalid → ValueError)
- quiet-period gate (#brief 만 — 60s 이내 skip)
- high-priority bypass quiet-period
- claim → bucket → publish lifecycle
- success / failure / exception path
"""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from nuri.agents.actors.channel_dispatcher import ChannelDispatcher, main
from nuri.agents.base import ActorResult, Outcome
from nuri.core.db import get_db, init_db, mark_outbox_sent, outbox_health, query, stage_outbox


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "dispatcher.db"
    init_db(p)
    return p


@pytest.fixture
def patched_base(db_path):
    """base.run() audit DB redirect."""
    from nuri.core import db as db_module

    def _wrap(fn):
        def w(*a, **kw):
            kw.setdefault("db_path", db_path)
            return fn(*a, **kw)

        return w

    with (
        patch("nuri.agents.base.log_agent_audit", side_effect=_wrap(db_module.log_agent_audit)),
        patch("nuri.agents.base.start_agent_run", side_effect=_wrap(db_module.start_agent_run)),
        patch("nuri.agents.base.finish_agent_run", side_effect=_wrap(db_module.finish_agent_run)),
    ):
        yield db_path


@pytest.fixture
def endpoint(monkeypatch):
    client = httpx.Client
    monkeypatch.setenv("DISCORD_WEBHOOK_OPS", "https://example.invalid/outbox?thread_id=12&wait=false")
    monkeypatch.setenv("DISCORD_WEBHOOK_BRIEF", "https://example.invalid/outbox")

    def install(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))

    return install


def dispatch(path, channel="ops", *, force=False):
    return ChannelDispatcher().run({"channel": channel, "db_path": path, "force": force})


def row_states(path):
    return [(r["id"], r["status"]) for r in query("SELECT id, status FROM discord_outbox ORDER BY id", db_path=path)]


def test_invalid_channel_raises(patched_base):
    with pytest.raises(ValueError, match="channel must be"):
        dispatch(patched_base, "unknown_channel")


def test_no_pending_returns_skip(patched_base):
    result = dispatch(patched_base)
    assert result.outcome == Outcome.PASS
    assert result.output["skipped"] == "no-pending"


def test_publish_success(patched_base, endpoint):
    first = stage_outbox("ops", {"kind": "test"}, dedupe_key="private-fixture", db_path=patched_base)
    second = stage_outbox("ops", {"kind": "test"}, db_path=patched_base)
    received = []

    def accept(request):
        assert row_states(patched_base) == [(first, "sending"), (second, "sending")]
        assert dict(request.url.params) == {"thread_id": "12", "wait": "true"}
        embed = json.loads(request.content)["embeds"][0]
        assert embed["footer"]["text"] == f"auto digest · 출고 #{first} #{second}"
        assert "private-fixture" not in str(embed)
        received.append(embed)
        return httpx.Response(200, json={"id": "12345"})

    endpoint(accept)
    result = dispatch(patched_base)
    assert result.outcome == Outcome.PASS
    assert result.output["marked_sent_n"] == 2
    assert result.output["message_id"] == "12345"
    assert row_states(patched_base) == [(first, "sent"), (second, "sent")]
    assert len(received) == 1
    assert len(query("SELECT id FROM agent_messages WHERE http_status = 200", db_path=patched_base)) == 1


def test_confirmed_rejection_is_retryable(patched_base, endpoint):
    row = stage_outbox("ops", {"kind": "test"}, db_path=patched_base)
    statuses = [429, 200]

    def send(request):
        return httpx.Response(statuses.pop(0), json={"id": "765"})

    endpoint(send)
    first = dispatch(patched_base)
    assert first.outcome == Outcome.WARN
    assert first.output["http_status"] == 429
    assert row_states(patched_base) == [(row, "failed")]
    with get_db(patched_base) as conn:
        conn.execute("UPDATE discord_outbox SET scheduled_for = datetime('now', '-1 minute')")
    assert dispatch(patched_base).outcome == Outcome.PASS
    assert row_states(patched_base) == [(row, "sent")]
    assert statuses == []


def test_preparation_failure_is_retryable_and_sanitized(patched_base):
    row = stage_outbox("ops", {"kind": "test"}, db_path=patched_base)
    with patch("nuri.agents.discord.publisher.DiscordPublisher", side_effect=RuntimeError("private test detail")):
        result = dispatch(patched_base)
    assert result.outcome == Outcome.ERROR
    assert result.output["error"] == "dispatch preparation: RuntimeError"
    assert row_states(patched_base) == [(row, "failed")]


@pytest.mark.parametrize("failure", ["timeout", "server", "no-receipt", "audit"])
def test_ambiguous_delivery_is_never_resent(patched_base, endpoint, monkeypatch, failure):
    row = stage_outbox("ops", {"kind": "test"}, db_path=patched_base)
    received = []

    def accept(request):
        received.append(json.loads(request.content))
        if failure == "timeout":
            raise httpx.ReadTimeout("private webhook detail")
        if failure == "server":
            return httpx.Response(503, text="private backend diagnostic")
        if failure == "no-receipt":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": "765"})

    if failure == "audit":

        def unavailable(**kwargs):
            raise RuntimeError("private ledger error")

        monkeypatch.setattr("nuri.agents.discord.publisher.log_agent_message", unavailable)
    endpoint(accept)
    result = dispatch(patched_base)
    assert result.outcome == Outcome.WARN
    assert result.output["outbox_ids"] == [row]
    assert result.output["delivery_state"] == "delivery_unknown"
    assert "private" not in result.output["error"]
    assert row_states(patched_base) == [(row, "delivery_unknown")]
    assert dispatch(patched_base).output["skipped"] == "no-pending"
    assert len(received) == 1


def test_interrupted_after_acceptance_retains_a_single_receipt(patched_base, endpoint, monkeypatch):
    row = stage_outbox("ops", {"kind": "test"}, db_path=patched_base)
    received = []

    def accept(request):
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "765"})

    def stop_before_ack(*args, **kwargs):
        raise SystemExit("synthetic crash")

    endpoint(accept)
    with monkeypatch.context() as during_crash:
        during_crash.setattr("nuri.agents.actors.channel_dispatcher.mark_outbox_sent", stop_before_ack)
        with pytest.raises(SystemExit, match="synthetic crash"):
            dispatch(patched_base)
    assert row_states(patched_base) == [(row, "sending")]
    with get_db(patched_base) as conn:
        conn.execute("UPDATE discord_outbox SET claimed_at = datetime('now', '-1 hour')")
    assert dispatch(patched_base).output["skipped"] == "no-pending"
    assert outbox_health(db_path=patched_base)["by_channel"]["ops"]["delivery_unknown"] == 1
    assert row_states(patched_base) == [(row, "delivery_unknown")]
    assert len(received) == 1


@pytest.mark.parametrize("short_ack", [True, False])
def test_incomplete_local_ack_is_never_reported_as_sent(patched_base, endpoint, monkeypatch, short_ack):
    first = stage_outbox("ops", {}, db_path=patched_base)
    second = stage_outbox("ops", {}, db_path=patched_base)
    endpoint(lambda _: httpx.Response(200, json={"id": "765"}))

    def incomplete_ack(ids, token, db_path):
        if short_ack:
            return mark_outbox_sent(ids[:1], token, db_path=db_path)
        raise RuntimeError("synthetic ack failure")

    monkeypatch.setattr("nuri.agents.actors.channel_dispatcher.mark_outbox_sent", incomplete_ack)
    result = dispatch(patched_base)
    assert result.outcome != Outcome.PASS
    assert result.output["message_id"] == "765"
    if short_ack:
        assert result.output["marked_sent_n"] == 1
        assert result.outcome == Outcome.ERROR
    assert row_states(patched_base) == [
        (first, "sent" if short_ack else "delivery_unknown"),
        (second, "delivery_unknown"),
    ]


@pytest.mark.parametrize("expiry", ["lease", "publication"])
def test_partial_expiry_blocks_the_entire_digest(patched_base, endpoint, monkeypatch, expiry):
    import nuri.agents.actors.channel_dispatcher as dispatcher

    first = stage_outbox("ops", {}, db_path=patched_base)
    second = stage_outbox("ops", {}, db_path=patched_base)
    begin = dispatcher.begin_outbox_delivery
    received = []
    endpoint(lambda request: received.append(request))

    def expire_one(ids, token, db_path):
        with get_db(db_path) as conn:
            if expiry == "lease":
                conn.execute("UPDATE discord_outbox SET claimed_at=datetime('now','-1 hour') WHERE id=?", (second,))
            else:
                conn.execute("UPDATE discord_outbox SET expires_at=datetime('now') WHERE id=?", (second,))
        return begin(ids, token, db_path=db_path)

    monkeypatch.setattr(dispatcher, "begin_outbox_delivery", expire_one)
    result = dispatch(patched_base)
    assert result.outcome == Outcome.WARN
    assert result.output["skipped"] == "claim-lost"
    assert result.output["outbox_ids"] == [first, second]
    assert received == []
    assert row_states(patched_base) == [
        (first, "pending"),
        (second, "expired" if expiry == "publication" else "pending"),
    ]


@pytest.mark.parametrize(
    ("priority", "force", "expected"), [("normal", False, 0), ("high", False, 1), ("normal", True, 1)]
)
def test_brief_quiet_period(patched_base, endpoint, priority, force, expected):
    row = stage_outbox("brief", {"kind": "INFO"}, priority=priority, db_path=patched_base)
    references = []

    def accept(request):
        references.append(json.loads(request.content)["embeds"][0]["footer"]["text"])
        return httpx.Response(200, json={"id": "765"})

    endpoint(accept)
    result = dispatch(patched_base, "brief", force=force)
    assert result.outcome == Outcome.PASS
    assert len(references) == expected
    if expected:
        assert references[0].endswith(f" · 출고 #{row}")
    else:
        assert result.output["skipped"] == "quiet-period"


class TestChannelDispatcherCli:
    @pytest.mark.parametrize(("outcome", "exit_code"), [(Outcome.PASS, 0), (Outcome.WARN, 1)])
    def test_cli_runs(self, patched_base, monkeypatch, capsys, outcome, exit_code):
        """CLI main(): argparse + run + print (lines 191-201)."""

        monkeypatch.setattr(
            ChannelDispatcher, "run", lambda *args: ActorResult(output={"channel": "ops"}, outcome=outcome)
        )
        rc = main(["ops"])
        assert rc == exit_code
        out = capsys.readouterr().out
        assert "ops:" in out


def test_fifty_nonconsecutive_ids_fit_one_digest(patched_base, endpoint):
    from nuri.agents.actors.channel_dispatcher import MAX_EVENTS_PER_DIGEST

    with get_db(patched_base) as conn:
        conn.execute(
            "INSERT INTO discord_outbox(id,channel,payload_json) VALUES (9000000000000000000,'incidents','{}')"
        )
    ids = []
    for i in range(MAX_EVENTS_PER_DIGEST):
        ids.append(stage_outbox("ops", {"kind": str(i), "summary": "x" * 1000}, db_path=patched_base))
        stage_outbox("incidents", {"kind": "other"}, db_path=patched_base)
    embeds = []

    def receive(request):
        embeds.extend(json.loads(request.content)["embeds"])
        return httpx.Response(200, json={"id": "765"})

    endpoint(receive)
    assert dispatch(patched_base).outcome == Outcome.PASS
    [embed] = embeds
    assert embed["footer"]["text"].split(" · 출고 ")[1].split() == [f"#{row_id}" for row_id in ids]
    assert len(str(ids[0])) == 19
    total = sum(len(embed[key]) for key in ("title", "description"))
    total += len(embed["author"]["name"]) + len(embed["footer"]["text"])
    total += sum(len(field["name"]) + len(field["value"]) for field in embed["fields"])
    assert total <= 6000
