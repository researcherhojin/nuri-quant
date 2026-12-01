"""당일 재발행의 방향·정산·기존 원장 호환성을 검증한다."""

import json
from datetime import datetime

import pytest

from nuri.agents.actors.forward_outcome_tracker import ForwardOutcomeTracker
from nuri.core import db, timezone
from nuri.core.db import connection, ledger_seal
from nuri.quant.validation.decision_alpha import fetch_sample, sample_membership
from nuri.trading.agents.consensus.models import ConsensusResult
from nuri.trading.agents.consensus.persistence import save_to_recommendations

EMITTED = "2026-07-10"
MATURED = "2026-08-10"


def seed_prices(path, day, close):
    with db.get_db(path) as conn:
        conn.executemany(
            "INSERT INTO prices(ticker, date, close) VALUES(?,?,?)",
            [("SYN", day, close), ("SPY", day, 100)],
        )


def save(action, path):
    result = ConsensusResult("SYN", action, 70, 0.7, [], [], "합성 판단")
    save_to_recommendations([result], db_path=path)


def test_benchmark_settlement_reports_only_rows_actually_updated(tmp_path):
    db_path = tmp_path / "settlement.db"
    db.init_db(db_path)
    with db.get_db(db_path) as conn:
        for decision_id, benchmark in (("accepted", "SPY"), ("deferred", "SPY"), ("overflow", "SYN_BENCH")):
            conn.execute(
                """INSERT INTO agent_decisions
                   (decision_id,ticker,as_of_date,action,conviction,inputs_json,rationale_json,status)
                   VALUES (?,'SYN',?,'BUY',0.5,'{}','{}','emitted')""",
                (decision_id, EMITTED),
            )
            conn.execute(
                """INSERT INTO decision_outcomes
                   (decision_id,observation_window,tracked_as_of_date,realized_return,benchmark_ticker,hypothesis_validation)
                   VALUES (?,30,?,0.12,?,'pass')""",
                (decision_id, MATURED, benchmark),
            )
        conn.executemany("INSERT INTO prices(ticker,date,close) VALUES ('SPY',?,?)", [(EMITTED, 100), (MATURED, 105)])
        conn.executemany(
            "INSERT INTO prices(ticker,date,close) VALUES ('SYN_BENCH',?,?)", [(EMITTED, 1e-308), (MATURED, 1e308)]
        )
        conn.execute("""CREATE TRIGGER defer_one BEFORE UPDATE OF alpha ON decision_outcomes
                        WHEN OLD.decision_id='deferred' BEGIN SELECT RAISE(IGNORE); END""")
    (settled,) = db.settle_pending_benchmarks([30], MATURED, 10, "synthetic", db_path=db_path)
    assert settled["decision_id"] == "accepted"
    assert settled["alpha"] == pytest.approx(0.07)
    assert db.query(
        "SELECT alpha, benchmark_return, run_id FROM decision_outcomes WHERE decision_id='deferred'", db_path=db_path
    ) == [{"alpha": None, "benchmark_return": None, "run_id": None}]
    assert db.query(
        "SELECT alpha, benchmark_return FROM decision_outcomes WHERE decision_id='overflow'", db_path=db_path
    ) == [{"alpha": None, "benchmark_return": None}]


@pytest.mark.parametrize("mirrored_before_rerun", [False, True])
def test_later_buy_is_diagnostic_and_preserves_original_sell(tmp_path, monkeypatch, mirrored_before_rerun):
    path = tmp_path / "ledger.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(timezone, "today_kst", lambda: EMITTED)
    monkeypatch.setattr("nuri.agents.actors.forward_outcome_tracker.today_kst", lambda: MATURED)

    seed_prices(path, EMITTED, 100)
    save("SELL", path)
    if mirrored_before_rerun:
        assert db.backfill_agent_decisions_from_recommendations(path) == 1
    with db.get_db(path) as conn:
        conn.execute("UPDATE recommendations SET outcome_30d=10, hit=0, hit_quality=0 WHERE ticker='SYN'")
    save("BUY", path)
    save("BUY", path)
    seed_prices(path, MATURED, 110)

    (archive,) = db.query("SELECT * FROM recommendation_history", db_path=path)
    assert archive["action"] == "SELL"
    previous = json.loads(archive["snapshot_json"])
    assert (previous["entry_price"], previous["outcome_30d"], previous["hit"]) == (100, 10, 0)
    current = db.query("SELECT outcome_30d, hit FROM recommendations", db_path=path)[0]
    assert (current["outcome_30d"], current["hit"]) == (None, None)
    assert archive["decision_id"] == "rec_1"
    initial = fetch_sample(db_path=path, as_of=MATURED)
    assert (initial.n, initial.n_missing_closed, initial.n_ambiguous_publications) == (0, 0, 1)
    for _ in range(2):
        ForwardOutcomeTracker().run({"action": "scan", "windows": [30]})
        sample = fetch_sample(db_path=path, as_of=MATURED)
        assert (sample.n, sample.n_missing_closed, sample.n_ambiguous_publications) == (0, 0, 1)
    detail = db.get_decision_ledger("SYN", EMITTED, db_path=path)
    assert detail["recommendation"]["decision_id"] == "rec_1_v2"
    assert sample_membership(detail["recommendation"])["sample"] == "diagnostic"
    assert fetch_sample(db_path=path, as_of=EMITTED).n_ambiguous_publications == 0
    assert [o["alpha"] for o in detail["outcomes"]] == [0.1]

    save("SELL", path)
    save("BUY", path)
    assert db.get_decision_ledger("SYN", EMITTED, db_path=path)["outcomes"] == []
    assert db.query("SELECT revision FROM current_recommendation_publications", db_path=path)[0]["revision"] == 4
    assert (
        db.query("SELECT alpha FROM decision_outcomes WHERE decision_id = 'rec_1_v2'", db_path=path)[0]["alpha"] == 0.1
    )


@pytest.mark.parametrize("mirrored_before_rerun", [False, True])
def test_original_buy_settles_under_original_id_after_reruns(tmp_path, monkeypatch, mirrored_before_rerun):
    path = tmp_path / "first-buy.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(timezone, "today_kst", lambda: EMITTED)
    monkeypatch.setattr("nuri.agents.actors.forward_outcome_tracker.today_kst", lambda: MATURED)
    seed_prices(path, EMITTED, 100)
    save("BUY", path)
    if mirrored_before_rerun:
        assert db.backfill_agent_decisions_from_recommendations(path) == 1
    save("SELL", path)
    seed_prices(path, MATURED, 110)

    sample = fetch_sample(db_path=path, as_of=MATURED)
    assert (sample.n, sample.n_missing_closed, sample.n_ambiguous_publications) == (0, 1, 0)
    for action in ("SELL", "BUY", "BUY"):
        save(action, path)
        ForwardOutcomeTracker().run({"action": "scan", "windows": [30], "max_decisions": 1})
        sample = fetch_sample(db_path=path, as_of=MATURED)
        assert [(d["decision_id"], d["alpha"]) for d in sample.decisions] == [("rec_1", 0.1)]
        assert (sample.n_missing_closed, sample.n_ambiguous_publications) == (0, 0)
    original = db.query("SELECT action,status FROM agent_decisions WHERE decision_id='rec_1'", db_path=path)
    assert original == [{"action": "BUY", "status": "superseded"}]


@pytest.mark.parametrize("reissued", [False, True])
def test_delayed_benchmark_settles_the_frozen_superseded_buy(tmp_path, monkeypatch, reissued):
    path = tmp_path / "late-benchmark.db"
    db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(timezone, "today_kst", lambda: EMITTED)
    monkeypatch.setattr("nuri.agents.actors.forward_outcome_tracker.today_kst", lambda: MATURED)
    seed_prices(path, EMITTED, 100)
    save("BUY", path)
    if reissued:
        save("UNKNOWN", path)
        detail = db.get_decision_ledger("SYN", EMITTED, db_path=path)
        assert sample_membership(detail["recommendation"])["sample"] == "untracked"
    else:
        db.backfill_agent_decisions_from_recommendations(path)
        with db.get_db(path) as conn:
            conn.execute("UPDATE agent_decisions SET status='superseded' WHERE decision_id='rec_1'")
    with db.get_db(path) as conn:
        conn.execute("INSERT INTO prices(ticker,date,close) VALUES('SYN',?,110)", (MATURED,))
    tracker = ForwardOutcomeTracker()
    tracker.run({"action": "scan", "windows": [30]})
    observed = db.query("SELECT realized_return,alpha FROM decision_outcomes WHERE decision_id='rec_1'", db_path=path)
    assert observed == [{"realized_return": 0.1, "alpha": None}]
    with db.get_db(path) as conn:
        conn.execute("UPDATE prices SET close=90 WHERE ticker='SYN' AND date=?", (MATURED,))
        conn.execute("INSERT INTO prices(ticker,date,close) VALUES('SPY',?,102)", (MATURED,))
    missing = fetch_sample(db_path=path, as_of=MATURED)
    assert (missing.n, missing.n_missing_closed) == (0, 1)
    tracker.run({"action": "scan", "windows": [30]})
    sample = fetch_sample(db_path=path, as_of=MATURED)
    assert [(d["decision_id"], d["alpha"]) for d in sample.decisions] == [("rec_1", 0.08)]
    with db.get_db(path) as conn:
        conn.execute("UPDATE agent_decisions SET status='blocked' WHERE decision_id='rec_1'")
    blocked = fetch_sample(db_path=path, as_of=MATURED)
    assert (blocked.n, blocked.n_missing_closed) == (0, 1)


def test_unresolved_source_counts_only_for_a_settled_in_scope_buy(tmp_path):
    path = tmp_path / "legacy-buy.db"
    db.init_db(path)
    seed_prices(path, MATURED, 110)
    for index, (ticker, date, action) in enumerate(
        (
            ("SYN", EMITTED, "BUY"),
            ("SYN-B", "2026-07-07", "BUY"),
            ("SYN-C", "2027-05-16", "BUY"),
            ("123456.KQ", EMITTED, "BUY"),
            ("SYN-D", EMITTED, "SELL"),
        ),
        1,
    ):
        with db.get_db(path) as conn:
            conn.execute(
                "INSERT INTO recommendations(id,date,ticker,action) VALUES(?,?,?,'HOLD')", (index, date, ticker)
            )
            conn.execute(
                """INSERT INTO recommendation_history(recommendation_id,revision,decision_id,ticker,emit_date,action,snapshot_json)
                   VALUES (?,1,?,?,?,?,?)""",
                (index, f"rec_{index}", ticker, date, action, '{"origin":"legacy_mirror"}'),
            )
    assert fetch_sample(db_path=path, as_of=EMITTED).n_ambiguous_publications == 0
    settled = fetch_sample(db_path=path, as_of=MATURED)
    assert (settled.n, settled.n_missing_closed, settled.n_ambiguous_publications) == (0, 0, 1)


def test_upgrade_preserves_conflicting_legacy_outcome_and_seal(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 78])
        db.init_db(path)
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr("nuri.agents.actors.forward_outcome_tracker.today_kst", lambda: MATURED)
    with db.get_db(path) as conn:
        conn.execute("INSERT INTO recommendations(date,ticker,action) VALUES(?,'SYN','BUY')", (EMITTED,))
        conn.executemany(
            """INSERT INTO agent_decisions(decision_id,ticker,as_of_date,action,conviction,inputs_json,rationale_json,status)
               VALUES(?,'SYN',?,? ,0.5,'{}','{}','emitted')""",
            [("rec_1", EMITTED, "SELL"), ("manual", EMITTED, "HOLD")],
        )
        conn.execute(
            """INSERT INTO decision_outcomes(decision_id,observation_window,tracked_as_of_date,
                                             realized_return,alpha,hypothesis_validation)
               VALUES('rec_1',30,?,-0.10,-0.10,'reject')""",
            (MATURED,),
        )
        conn.execute(
            """CREATE TRIGGER fail_upgrade BEFORE INSERT ON schema_version WHEN NEW.version = 79
               BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"""
        )
    seed_prices(path, EMITTED, 100)
    seed_prices(path, MATURED, 110)
    ledger_seal.seal_closed_days(MATURED, db_path=path)

    with pytest.raises(db.DatabaseError, match="simulated interruption"):
        db.init_db(path)
    assert not db.query("SELECT name FROM sqlite_master WHERE name='recommendation_history'", db_path=path)
    with db.get_db(path) as conn:
        conn.execute("DROP TRIGGER fail_upgrade")
    db.init_db(path)
    db.init_db(path)
    assert ledger_seal.verify(db_path=path) == []
    initial = fetch_sample(db_path=path, as_of=MATURED)
    assert (initial.n, initial.n_missing_closed, initial.n_ambiguous_publications) == (0, 0, 1)
    ForwardOutcomeTracker().run({"action": "scan", "windows": [30]})
    sample = fetch_sample(db_path=path, as_of=MATURED)
    assert (sample.n, sample.n_missing_closed, sample.n_ambiguous_publications) == (0, 0, 1)
    rows = db.query("SELECT decision_id, alpha FROM decision_outcomes ORDER BY decision_id", db_path=path)
    assert [(r["decision_id"], r["alpha"]) for r in rows] == [("rec_1", -0.1), ("rec_1_v2", 0.1)]
    assert (
        db.query("SELECT status FROM agent_decisions WHERE decision_id='manual'", db_path=path)[0]["status"]
        == "emitted"
    )
    snapshot = db.query("SELECT snapshot_json FROM recommendation_history", db_path=path)[0]["snapshot_json"]
    assert json.loads(snapshot)["origin"] == "legacy_mirror"
    for mutation in (
        "UPDATE recommendation_history SET action = 'BUY'",
        "DELETE FROM recommendation_history",
        "INSERT OR REPLACE INTO recommendation_history SELECT * FROM recommendation_history",
    ):
        with pytest.raises(db.DatabaseError, match="append-only"), db.get_db(path) as conn:
            conn.execute(mutation)


def test_return_tracker_discards_measurement_if_publication_changes_mid_scan(tmp_path, monkeypatch):
    from nuri.trading.recommend import tracker

    path = tmp_path / "changed_during_scan.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute(
            "INSERT INTO recommendations(date,ticker,action,entry_price) VALUES(?,'SYN','SELL',100)",
            (EMITTED,),
        )
    monkeypatch.setattr(timezone, "kst_now", lambda: datetime.fromisoformat(MATURED))

    def close_after_new_publication(*args, **kwargs):
        with db.get_db(path) as conn:
            conn.execute("UPDATE recommendations SET action='BUY' WHERE ticker='SYN'")
        return 110

    monkeypatch.setattr(tracker, "_forward_close_at_horizon", close_after_new_publication)
    assert tracker.track_outcomes(db_path=path) == 0
    row = db.query("SELECT action, outcome_30d, hit FROM recommendations", db_path=path)[0]
    assert (row["action"], row["outcome_30d"], row["hit"]) == ("BUY", None, None)
    assert tracker.track_outcomes(db_path=path) == 1
    row = db.query("SELECT outcome_30d, hit FROM recommendations", db_path=path)[0]
    assert (row["outcome_30d"], row["hit"]) == (10, 1)


def test_two_startups_with_same_pending_revision_upgrade_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / "concurrent-upgrade.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 78])
        db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute("INSERT INTO recommendations(date,ticker,action) VALUES(?,'SYN','BUY')", (EMITTED,))
        conn.execute(
            """INSERT INTO agent_decisions(decision_id,ticker,as_of_date,action,conviction,inputs_json,rationale_json,status)
               VALUES('rec_1','SYN',?,'SELL',0.5,'{}','{}','emitted')""",
            (EMITTED,),
        )
    monkeypatch.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 79])
    rendezvous = Barrier(2, timeout=5)

    def upgrade():
        entered_together = []

        def before_write(sql):
            if sql.strip().rstrip(";") == "BEGIN IMMEDIATE":
                # 두 연결이 모두 스키마 78을 읽은 뒤 쓰기 잠금을 경쟁한다.
                entered_together.append(rendezvous.wait())

        with db.get_db(path) as conn:
            conn.set_trace_callback(before_write)
            connection._apply_migrations(conn)
        assert len(entered_together) == 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(upgrade) for _ in range(2)]
        for task in tasks:
            task.result()
    assert db.get_schema_version(path) == 79
    assert db.query("SELECT decision_id FROM recommendation_history", db_path=path) == [{"decision_id": "rec_1"}]
