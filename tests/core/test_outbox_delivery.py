"""합성 큐에서 네트워크 경계·기한·재시작·레거시 업그레이드를 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from nuri.core import db
from nuri.core.db import connection


@pytest.fixture
def path(tmp_path):
    result = tmp_path / "deliveries.db"
    db.init_db(result)
    return result


def test_delivery_attempts_classify_lost_ack_and_redact_transport_data(path):
    key = "private-event"
    first = db.stage_outbox("brief", {"secret": "sensitive"}, dedupe_key=key, actor_name="private-actor", db_path=path)
    assert first is not None
    token, rows = db.claim_pending_outbox("brief", db_path=path)
    ids = [r["id"] for r in rows]
    assert ids == [first] and rows[0]["expires_at"] is None
    assert not db.begin_outbox_delivery(ids, "someone-else", db_path=path)
    assert db.begin_outbox_delivery(ids, token, db_path=path)
    assert not db.begin_outbox_delivery(ids, token, db_path=path)
    assert db.mark_outbox_uncertain(ids, token, "secret-token", db_path=path) == 1
    assert db.mark_outbox_sent(ids, token, db_path=path) == 0
    assert db.mark_outbox_failed(ids, token, "secret-token", db_path=path) == 0
    assert db.claim_pending_outbox("brief", db_path=path)[1] == []
    assert db.stage_outbox("brief", {}, dedupe_key=key, run_id="second-run", retry_rejected=True, db_path=path) is None
    history = db.list_outbox_deliveries(
        outbox_id=first, channel="brief", status="delivery_unknown", dedupe_key=key, db_path=path
    )
    assert len(history) == 1
    record = history[0]
    assert set(record) == {
        "id",
        "channel",
        "status",
        "priority",
        "created_at",
        "scheduled_for",
        "expires_at",
        "sent_at",
        "attempt_count",
        "attempts",
    }
    assert record["attempt_count"] == 1 and record["sent_at"] is None
    (attempt,) = record["attempts"]
    assert set(attempt) == {"attempt", "claimed_at", "started_at", "finished_at", "outcome"}
    assert attempt["attempt"] == 1 and attempt["outcome"] == "delivery_unknown"
    assert attempt["claimed_at"] <= attempt["started_at"] <= attempt["finished_at"]
    assert all(
        private not in str(history)
        for private in ("private-event", "sensitive", "secret-token", "private-actor", token)
    )
    assert db.query("SELECT last_error FROM discord_outbox", db_path=path)[0]["last_error"] == "delivery_unknown"
    assert db.list_outbox_deliveries(dedupe_key="another-event", db_path=path) == []


def test_claim_and_digest_preflight_expire_without_sending_siblings(path):
    stale = db.stage_outbox("brief", {}, expires_at="2000-01-01T00:00:00+09:00", db_path=path)
    fresh = db.stage_outbox("brief", {}, expires_at="2199-01-01T00:00:00+09:00", db_path=path)
    aging = db.stage_outbox("brief", {}, expires_at="2198-01-01 00:00:00", db_path=path)
    assert stale is not None and fresh is not None and aging is not None
    token, rows = db.claim_pending_outbox("brief", db_path=path)
    assert [r["id"] for r in rows] == [fresh, aging]
    assert rows[0]["expires_at"] == "2198-12-31 15:00:00"
    with db.get_db(path) as conn:
        conn.execute("UPDATE discord_outbox SET expires_at=datetime('now') WHERE id=?", (aging,))
    assert not db.begin_outbox_delivery([fresh, aging], token, db_path=path)
    assert not db.begin_outbox_delivery([], token, db_path=path)
    (stale_history,) = db.list_outbox_deliveries(outbox_id=stale, db_path=path)
    assert (stale_history["status"], stale_history["attempts"]) == ("expired", [])
    (expired,) = db.list_outbox_deliveries(outbox_id=aging, db_path=path)
    assert expired["status"] == "expired" and expired["attempts"][0]["started_at"] is None
    token2, rows = db.claim_pending_outbox("brief", db_path=path)
    assert [r["id"] for r in rows] == [fresh]
    assert db.begin_outbox_delivery([fresh], token2, db_path=path)
    assert db.mark_outbox_sent([fresh], token2, db_path=path) == 1
    (sent,) = db.list_outbox_deliveries(outbox_id=fresh, db_path=path)
    assert [a["outcome"] for a in sent["attempts"]] == ["released", "sent"]
    assert sent["attempts"][0]["started_at"] is None and sent["sent_at"]


def test_stale_claim_before_and_after_network_boundary(path, caplog):
    pre = db.stage_outbox("ops", {}, db_path=path)
    post = db.stage_outbox("ops", {}, db_path=path)
    assert pre is not None and post is not None
    token, _ = db.claim_pending_outbox("ops", db_path=path)
    assert db.begin_outbox_delivery([post], token, db_path=path)
    with db.get_db(path) as conn:
        conn.execute("UPDATE discord_outbox SET claimed_at=datetime('now','-1 hour')")
    assert not db.begin_outbox_delivery([pre], token, db_path=path)
    again, rows = db.claim_pending_outbox("ops", db_path=path)
    assert [r["id"] for r in rows] == [pre] and again != token
    assert db.claim_pending_outbox("ops", db_path=path)[1] == []
    assert caplog.text.count("delivery_unknown after lease expiry: channel=ops count=1") == 1
    assert db.mark_outbox_sent([post], token, db_path=path) == 0
    (unknown,) = db.list_outbox_deliveries(status="delivery_unknown", db_path=path)
    assert unknown["id"] == post and unknown["attempts"][0]["outcome"] == "delivery_unknown"


def test_rejected_retry_reuses_original_row_history_and_recurring_ops_can_recur(path):
    first = db.stage_outbox("ops", {}, dedupe_key="alarm", run_id="first-run", db_path=path)
    assert first is not None
    token, _ = db.claim_pending_outbox("ops", db_path=path)
    ids = [first]
    assert db.begin_outbox_delivery(ids, token, db_path=path)
    assert db.mark_outbox_failed(ids, token, "invalid", drop=True, db_path=path) == 1
    assert db.stage_outbox("ops", {}, dedupe_key="alarm", run_id="first-run", db_path=path) is None
    assert (
        db.stage_outbox("ops", {}, dedupe_key="alarm", run_id="first-run", retry_rejected=True, db_path=path) == first
    )
    token2, _ = db.claim_pending_outbox("ops", db_path=path)
    assert db.begin_outbox_delivery(ids, token2, db_path=path)
    assert db.mark_outbox_sent(ids, token2, db_path=path) == 1
    second = db.stage_outbox("ops", {}, dedupe_key="alarm", run_id="second-run", db_path=path)
    assert second and second != first
    assert db.list_outbox_deliveries(limit=1, db_path=path)[0]["id"] == second
    (summary,) = db.list_outbox_deliveries(outbox_id=first, db_path=path)
    assert [a["outcome"] for a in summary["attempts"]] == ["dropped", "sent"]


def test_concurrent_stage_and_claim_each_yield_one_owner(path):
    def race(fn):
        gate = Barrier(2, timeout=10)

        def run():
            gate.wait()
            return fn()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(run) for _ in range(2)]
            return [call.result() for call in calls]

    staged = race(lambda: db.stage_outbox("brief", {}, dedupe_key="one", db_path=path))
    assert staged.count(None) == 1
    owners = race(lambda: db.claim_pending_outbox("brief", db_path=path))
    ((token, rows),) = [result for result in owners if result[1]]
    assert [row["id"] for row in rows] == [next(i for i in staged if i)]
    assert sorted(race(lambda: db.begin_outbox_delivery([rows[0]["id"]], token, db_path=path))) == [False, True]


def test_legacy_upgrade_backfills_deadlines_quarantines_uncertainty_and_can_retry(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 79])
        db.init_db(path)
    with db.get_db(path) as conn:
        conn.executemany(
            "INSERT INTO discord_outbox(channel,status,payload_json,dedupe_key,created_at,attempt_count) VALUES(?,?,?,?,?,?)",
            [
                ("brief", "pending", '{"kind":"BUY","date":"2000-12-01"}', "old", "2001-01-01 00:00:00", 0),
                (
                    "brief",
                    "pending",
                    '{"kind":"INFO","date":"2199-12-01"}',
                    "postmarket-us-2199-12-01",
                    "2000-01-01 00:00:00",
                    0,
                ),
                (
                    "brief",
                    "pending",
                    '{"kind":"INFO","date":"2000-12-01"}',
                    "alpha-progress:2000-12",
                    "2000-01-01 00:00:00",
                    0,
                ),
                ("brief", "pending", '{"kind":"REVIEW","date":"2000-02-31"}', "bad-date", "2199-01-01 00:00:00", 0),
                ("brief", "pending", '{"kind":"SELL"}', "fallback", "2000-01-01 22:00:00", 0),
                ("ops", "claimed", "{}", "mid-flight", "2000-01-01 00:00:00", 3),
                ("ops", "failed", "{}", "legacy-timeout", "2000-01-01 00:00:00", 2),
                ("ops", "sent", "{}", "legacy-sent", "2000-01-01 00:00:00", 1),
            ],
        )
        conn.execute("UPDATE sqlite_sequence SET seq=500 WHERE name='discord_outbox'")
        conn.execute("""CREATE TRIGGER stop_upgrade BEFORE INSERT ON schema_version WHEN NEW.version=80
                        BEGIN SELECT RAISE(ABORT,'synthetic abort'); END""")
    with pytest.raises(db.DatabaseError, match="synthetic abort"):
        db.init_db(path)
    assert db.get_schema_version(path) == 79
    assert db.query("SELECT status FROM discord_outbox WHERE dedupe_key='mid-flight'", db_path=path) == [
        {"status": "claimed"}
    ]
    with db.get_db(path) as conn:
        conn.execute("DROP TRIGGER stop_upgrade")
    gate = Barrier(2, timeout=10)

    def upgrade():
        with db.get_db(path) as conn:

            def before_execute(sql):
                if sql == "BEGIN IMMEDIATE":
                    gate.wait()

            conn.set_trace_callback(before_execute)
            connection._apply_migrations(conn)

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(upgrade) for _ in range(2)]
        for call in calls:
            call.result()
    assert db.get_schema_version(path) == 80
    result = {
        r["dedupe_key"]: (r["status"], r["expires_at"])
        for r in db.query("SELECT dedupe_key,status,expires_at FROM discord_outbox", db_path=path)
    }
    assert result == {
        "old": ("expired", "2000-12-01 15:00:00"),
        "postmarket-us-2199-12-01": ("expired", "1970-01-01 00:00:00"),
        "alpha-progress:2000-12": ("pending", None),
        "bad-date": ("expired", "1970-01-01 00:00:00"),
        "fallback": ("expired", "2000-01-02 15:00:00"),
        "mid-flight": ("delivery_unknown", None),
        "legacy-timeout": ("delivery_unknown", None),
        "legacy-sent": ("sent", None),
    }
    for r in db.list_outbox_deliveries(channel="ops", db_path=path):
        assert r["attempt_count"] > 0 and r["attempts"] == []
    assert db.stage_outbox("ops", {}, db_path=path) == 501


def test_reject_invalid_inputs(path):
    with pytest.raises(ValueError, match="invalid status"):
        db.list_outbox_deliveries(status="all", db_path=path)
    with pytest.raises(ValueError, match="invalid channel"):
        db.list_outbox_deliveries(channel="unknown", db_path=path)
    for limit in (0, 101):
        with pytest.raises(ValueError, match="limit"):
            db.list_outbox_deliveries(limit=limit, db_path=path)
    with pytest.raises(ValueError):
        db.stage_outbox("ops", {}, expires_at="malformed", db_path=path)
    with pytest.raises(ValueError, match="dedupe_window_days"):
        db.stage_outbox("ops", {}, dedupe_window_days=-1, db_path=path)
    with pytest.raises(ValueError):
        db.claim_pending_outbox("ops", limit=0, db_path=path)


def test_legacy_pending_copy_cannot_resend_an_ambiguous_or_sent_brief(tmp_path, monkeypatch):
    path = tmp_path / "duplicates.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 79])
        db.init_db(path)
    with db.get_db(path) as conn:
        conn.executemany(
            "INSERT INTO discord_outbox(channel, payload_json, dedupe_key, status, run_id) VALUES (?, '{}', ?, ?, ?)",
            [
                ("brief", "uncertain", "claimed", "one"),
                ("brief", "uncertain", "pending", "two"),
                ("brief", "success", "pending", "three"),
                ("brief", "success", "sent", "four"),
                ("brief", "repeat", "pending", "five"),
                ("brief", "repeat", "pending", "six"),
                ("ops", "recurs", "sent", "first"),
                ("ops", "recurs", "pending", "next"),
            ],
        )
    db.init_db(path)
    assert [r["id"] for r in db.claim_pending_outbox("brief", db_path=path)[1]] == [5]
    assert [r["id"] for r in db.claim_pending_outbox("ops", db_path=path)[1]] == [8]
    assert db.stage_outbox("brief", {}, dedupe_key="uncertain", retry_rejected=True, db_path=path) is None
    assert [r["id"] for r in db.list_outbox_deliveries(status="dropped", db_path=path)] == [6, 3, 2]


def test_released_claims_dont_consume_real_failure_retry_budget(path):
    from nuri.core.db.discord_outbox_ops import MAX_OUTBOX_ATTEMPTS

    row = db.stage_outbox("ops", {}, db_path=path)
    assert row is not None
    for _ in range(MAX_OUTBOX_ATTEMPTS):
        token, rows = db.claim_pending_outbox("ops", db_path=path)
        assert [r["id"] for r in rows] == [row]
        assert not db.begin_outbox_delivery([row, -1], token, db_path=path)
    token, _ = db.claim_pending_outbox("ops", db_path=path)
    assert db.begin_outbox_delivery([row], token, db_path=path)
    assert db.mark_outbox_failed([row], token, "definite rejection", db_path=path) == 1
    _, rows = db.claim_pending_outbox("ops", db_path=path)
    assert [r["id"] for r in rows] == [row]


def test_malformed_future_migration_rolls_back_preceding_statements(path, monkeypatch):
    invalid_sql = (
        "CREATE TABLE synthetic (v TEXT); INSERT INTO synthetic VALUES ('a;b'); INSERT INTO synthetic VALUES ('"
    )
    monkeypatch.setattr(connection, "_MIGRATIONS", [(81, "synthetic", invalid_sql)])
    with pytest.raises(db.DatabaseError):
        db.init_db(path)
    assert db.get_schema_version(path) == 80
    assert db.query("SELECT name FROM sqlite_master WHERE name='synthetic'", db_path=path) == []
