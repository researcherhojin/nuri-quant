"""주간 재검증 — 백테스트를 다시 돌린 결과로만 snapshot 이 저장된다 (#2211).

스케줄러의 `memory_snapshot` 잡은 마지막 `signal_results.csv` 를 읽기만 했다. 백테스트를 다시
돌리는 잡이 없어서 10-07 결과가 12-13 까지 매주 새 날짜로 저장됐고, 낡은 기준표가 신뢰도를 부풀렸다.

테스트는 잡을 **스케줄러가 부르는 그대로**(`SCHEDULES` 의 func/args) 실행한다 — 함수만 있고 배선이
빠진 상태를 초록으로 넘기지 않기 위해서다.
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest

from nuri.core.db import get_db, query
from nuri.core.timezone import kst_now, today_kst
from nuri.quant.regime import strategy_map
from nuri.quant.validation import analyst_backtest, scorecard, signal_backtest, superinvestor_backtest
from nuri.quant.validation.signal_backtest import SignalResult
from nuri.trading.engine import gate, memory

OLD_DAY = "2026-01-04"


def _trade(days_ago: int, return_pct: float) -> SignalResult:
    day = (kst_now().date() - timedelta(days=days_ago)).isoformat()
    return SignalResult(
        signal_id="gap_up",
        ticker="AAA",
        entry_date=day,
        entry_price=100.0,
        exit_date=day,
        exit_price=100.0 + return_pct,
        return_pct=return_pct,
        holding_days=5,
        won=return_pct > 0,
    )


def _run_job() -> None:
    """등록된 잡을 스케줄러와 같은 방식으로 실행한다."""
    from nuri.scheduler import SCHEDULES

    (job,) = [j for j in SCHEDULES if j["name"] == "memory_snapshot"]
    job["func"](*job["args"], **job.get("kwargs", {}))


def _last_run() -> dict:
    (row,) = query(
        "SELECT status, rows_collected, error_message FROM collector_runs WHERE collector_name = 'memory_snapshot'"
    )
    return dict(row)


def _tree(root) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def reports(tmp_path, monkeypatch):
    """임시 `data/reports` + 지난 검증 결과 + 게이트를 통과하는 가격 데이터."""
    root = tmp_path / "repo"
    report_dir = root / "data" / "reports"
    old = report_dir / OLD_DAY
    old.mkdir(parents=True)
    # 지난 결과: 최근 거래 1건이 전승 — 새 날짜로 저장되면 승률 100% 로 보인다
    old_results = [_trade(10, 5.0)]
    signal_backtest.save_backtest_csvs(old, old_results, signal_backtest.generate_scorecard(old_results))

    for mod in (signal_backtest, superinvestor_backtest, analyst_backtest, scorecard, memory, strategy_map):
        monkeypatch.setattr(mod, "REPORT_DIR", report_dir)
    monkeypatch.setattr(gate, "__file__", str(root / "nuri" / "trading" / "engine" / "gate.py"))
    try:
        from nuri.trading.engine import validation_run
    except ImportError:  # 수정 전 코드 — 아래 동작 단언이 실패해야 한다
        pass
    else:
        monkeypatch.setattr(validation_run, "REPORT_DIR", report_dir)

    with get_db() as conn:
        conn.executemany(
            "INSERT INTO prices (ticker, date, close) VALUES (?, ?, ?)",
            [(f"T{t}", f"d{d:04d}", 1.0) for t in range(5) for d in range(200)],
        )
    return report_dir


@pytest.fixture
def backtests(monkeypatch):
    """세 백테스트의 계산만 대역으로 바꾸고 호출 순서를 남긴다. CSV 기록·승격은 실제 코드."""
    calls: list[str] = []

    def signal(**_kw):
        calls.append("signal")
        return [_trade(10, -3.0), _trade(11, -2.0), _trade(12, 4.0)]

    def superinvestor(**_kw):
        calls.append("superinvestor")
        return []

    def analyst(**_kw):
        calls.append("analyst")
        return []

    monkeypatch.setattr(signal_backtest, "backtest_signals", signal)
    monkeypatch.setattr(superinvestor_backtest, "backtest_superinvestor", superinvestor)
    monkeypatch.setattr(analyst_backtest, "validate_estimates", analyst)
    return calls


class TestWeeklyJobRevalidatesFirst:
    def test_snapshot_is_computed_from_the_new_results(self, reports, backtests):
        _run_job()

        today = today_kst()
        rows = query(
            "SELECT trades, win_rate FROM strategy_memory "
            "WHERE snapshot_date = ? AND period = 'recent_90d' AND regime IS NULL",
            (today,),
        )
        assert [(r["trades"], r["win_rate"]) for r in rows] == [(3, 0.333)], "지난 결과(1건 100%)가 새 날짜로 저장됐다"
        assert {p.name for p in (reports / today).iterdir()} == {
            "signal_results.csv",
            "signal_scorecard.csv",
            "validation_report.html",
        }
        assert _last_run()["status"] == "finished"
        assert _last_run()["rows_collected"] > 0

    def test_steps_run_in_the_make_validate_order(self, reports, backtests, monkeypatch):
        real_gate, real_report, real_snapshot = (
            gate.check_gate,
            scorecard.generate_validation_report,
            memory.save_snapshot,
        )

        def log(name, fn):
            def wrapper(*a, **kw):
                backtests.append(name)
                return fn(*a, **kw)

            return wrapper

        monkeypatch.setattr(gate, "check_gate", log("gate", real_gate))
        monkeypatch.setattr(scorecard, "generate_validation_report", log("scorecard", real_report))
        monkeypatch.setattr(memory, "save_snapshot", log("snapshot", real_snapshot))

        _run_job()

        assert backtests == ["gate", "signal", "superinvestor", "analyst", "scorecard", "snapshot"]

    def test_other_artifacts_of_the_day_survive(self, reports, backtests):
        """같은 날 디렉터리에 이미 있는 증거 차트는 지우지 않는다."""
        chart = reports / today_kst() / "evidence" / "chart.html"
        chart.parent.mkdir(parents=True)
        chart.write_text("chart")

        _run_job()

        assert chart.read_text() == "chart"
        assert (reports / today_kst() / "signal_scorecard.csv").exists()

    def test_readers_see_the_old_scorecard_until_every_step_is_done(self, reports, backtests, monkeypatch):
        """도는 중에 최신 파일을 찾는 소비자는 만들다 만 결과가 아니라 지난 결과를 읽는다."""
        seen = []

        def analyst(**_kw):  # 시그널 CSV 는 이미 쓰인 시점
            seen.append(memory._find_latest_csv("signal_results.csv"))
            return []

        monkeypatch.setattr(analyst_backtest, "validate_estimates", analyst)

        _run_job()

        assert seen == [reports / OLD_DAY / "signal_results.csv"]
        assert memory._find_latest_csv("signal_results.csv") == reports / today_kst() / "signal_results.csv"

    def test_a_misdated_directory_cannot_supply_the_snapshot(self, reports, backtests):
        """snapshot 은 '가장 최근 파일' 을 다시 찾지 않고 방금 만든 결과를 넘겨받는다."""
        future = reports / "2999-01-01"
        future.mkdir()
        (future / "signal_results.csv").write_bytes((reports / OLD_DAY / "signal_results.csv").read_bytes())

        _run_job()

        rows = query("SELECT trades FROM strategy_memory WHERE period = 'all_time' AND regime IS NULL")
        assert [r["trades"] for r in rows] == [3]


class TestFailureKeepsTheLastGoodScorecard:
    """어떤 실패든 보고서 폴더는 바이트까지 그대로고 snapshot 은 없다."""

    @pytest.fixture(autouse=True)
    def _unchanged(self, reports, backtests):
        before = _tree(reports.parent)
        yield
        assert _tree(reports.parent) == before, "실패한 실행이 data/ 아래에 파일을 남기거나 바꿨다"
        assert list(reports.parent.iterdir()) == [reports], "임시 폴더가 남았다"
        assert [d.name for d in reports.iterdir()] == [OLD_DAY], "빈 날짜 폴더가 생겼다"
        assert query("SELECT COUNT(*) AS c FROM strategy_memory")[0]["c"] == 0, "낡은 결과가 새 날짜로 저장됐다"
        assert _last_run()["status"] == "failed"

    def test_gate_blocked(self, backtests, caplog):
        with get_db() as conn:
            conn.execute("DELETE FROM prices")

        _run_job()

        assert backtests == [], "게이트가 막았는데 백테스트가 돌았다"
        assert "prices_data" in _last_run()["error_message"]
        assert any(r.levelname == "ERROR" and "memory_snapshot" in r.message for r in caplog.records)

    @pytest.mark.parametrize(
        ("module", "attr"),
        [
            (signal_backtest, "backtest_signals"),
            (superinvestor_backtest, "backtest_superinvestor"),
            (analyst_backtest, "validate_estimates"),
            (scorecard, "generate_validation_report"),
            (memory, "save_snapshot"),
        ],
    )
    def test_a_step_raises(self, monkeypatch, module, attr):
        def boom(*_a, **_kw):
            raise RuntimeError("step failed")

        monkeypatch.setattr(module, attr, boom)

        _run_job()

        assert "step failed" in _last_run()["error_message"]

    def test_a_write_dies_halfway(self, monkeypatch):
        """scorecard CSV 를 쓰다 죽어도 반쪽 파일이 최신으로 읽히지 않는다."""
        real = pd.DataFrame.to_csv

        def half(self, path, *a, **kw):
            if str(path).endswith("signal_scorecard.csv"):
                path.write_text("signal_id,tick")
                raise OSError("disk full")
            return real(self, path, *a, **kw)

        monkeypatch.setattr(pd.DataFrame, "to_csv", half)

        _run_job()

        assert "disk full" in _last_run()["error_message"]

    def test_no_trades_is_a_failure_not_a_silent_reuse(self, monkeypatch):
        """거래 0건이면 CSV 가 안 만들어진다 — 지난 CSV 로 넘어가면 원래 버그 그대로다."""
        monkeypatch.setattr(signal_backtest, "backtest_signals", lambda **_kw: [])

        _run_job()

        assert "백테스트 결과 없음: signal_results.csv" in _last_run()["error_message"]


class TestSchedule:
    def test_runs_weekly_after_inputs_and_clear_of_other_jobs(self):
        from nuri.scheduler import SCHEDULES

        by_name = {j["name"]: j["cron"].split() for j in SCHEDULES}
        minute, hour, _, _, dow = by_name["memory_snapshot"]
        assert dow == "0"
        at = int(hour) * 60 + int(minute)

        def sunday(name):
            m, h, _, _, d = by_name[name]
            assert d == "0"
            return int(h) * 60 + int(m)

        # 입력 수집과 보존 정리(03:30) 뒤, 유지보수 스캔과 1년치 backfill 앞
        for earlier in ("superinvestors", "estimates", "db_maintenance", "wallstreet", "prune_reports"):
            assert sunday(earlier) < at
        for later in ("maintenance_audit", "stock_us_backfill"):
            assert at < sunday(later)
        assert int(minute) % 10 != 0, "정시(macro·news)와 10분 간격 잡을 피한다"


class TestCli:
    """`make validate` 는 스케줄러와 같은 진입점을 쓴다."""

    def test_success_exits_zero(self, reports, backtests):
        from nuri.trading.engine import validation_run

        assert validation_run.main() == 0
        assert query("SELECT COUNT(*) AS c FROM strategy_memory")[0]["c"] > 0

    def test_gate_block_exits_one(self, reports, backtests):
        from nuri.trading.engine import validation_run

        with get_db() as conn:
            conn.execute("DELETE FROM prices")

        assert validation_run.main() == 1
        assert backtests == []

    def test_make_validate_calls_it(self):
        from pathlib import Path

        makefile = (Path(__file__).resolve().parents[3] / "Makefile").read_text()
        recipe = makefile.split("\nvalidate:", 1)[1].split("\n\n", 1)[0].splitlines()[1:]
        assert [line.strip() for line in recipe] == ["$(PYTHON) -m nuri.trading.engine.validation_run"]


@pytest.mark.parametrize("filename", ["signal_results.csv", "signal_scorecard.csv"])
def test_header_only_output_keeps_previous_run(reports, backtests, monkeypatch, filename):
    from nuri.trading.engine import validation_run

    real = signal_backtest.main

    def header_only(args):
        from pathlib import Path

        real(args)
        path = Path(args[-1]) / filename
        path.write_text(path.read_text().splitlines()[0] + "\n")

    before = _tree(reports)
    monkeypatch.setattr(signal_backtest, "main", header_only)
    with pytest.raises(validation_run.ValidationError):
        validation_run.run_validation()
    assert _tree(reports) == before
    assert not query("SELECT id FROM strategy_memory")


@pytest.mark.parametrize("error", ["빈 스코어카드", "검증 보고서 생성 실패"])
def test_report_failure_preserves_previous_snapshot(reports, backtests, monkeypatch, error):
    from pathlib import Path

    from nuri.trading.engine import validation_run

    validation_run.run_validation()
    before = _tree(reports)
    snapshots = query("SELECT * FROM strategy_memory")
    monkeypatch.setattr(signal_backtest, "backtest_signals", lambda **kw: [_trade(1, 8)])
    if error == "빈 스코어카드":
        real = signal_backtest.main

        def empty_card(args):
            real(args)
            (Path(args[-1]) / "signal_scorecard.csv").write_bytes(b"")

        monkeypatch.setattr(signal_backtest, "main", empty_card)
    else:
        monkeypatch.setattr(scorecard, "generate_validation_report", lambda staged: None)

    with pytest.raises(validation_run.ValidationError, match=error):
        validation_run.run_validation()
    assert _tree(reports) == before
    assert query("SELECT * FROM strategy_memory") == snapshots


def test_failed_republication_rolls_back_and_can_retry(reports, backtests, monkeypatch):
    from nuri.api.routes import signals
    from nuri.trading.engine import validation_run
    from nuri.trading.recommend import candidates

    monkeypatch.setattr(signals, "__file__", str(reports.parent.parent / "nuri/api/routes/signals.py"))
    monkeypatch.setattr(candidates, "REPORT_DIR", reports)
    validation_run.run_validation()
    previous = candidates._load_scorecard()
    api = signals.get_scorecard()
    before = _tree(reports)
    snapshots = query("SELECT * FROM strategy_memory")
    monkeypatch.setattr(signal_backtest, "backtest_signals", lambda **kw: [_trade(1, 8)])
    replace = validation_run.os.replace

    def fail_scorecard(src, dst):
        if src.name == "signal_scorecard.csv":
            raise OSError("publish failed")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(validation_run.os, "replace", fail_scorecard)
        with pytest.raises(OSError, match="publish failed"):
            validation_run.run_validation()
    assert _tree(reports) == before
    assert query("SELECT * FROM strategy_memory") == snapshots
    assert candidates._load_scorecard() == previous
    assert signals.get_scorecard() == api
    assert validation_run.run_validation() > 0
    assert _tree(reports) != before


def test_first_publication_failure_preserves_readers_and_retry(reports, backtests, monkeypatch):
    from nuri.api.routes import signals
    from nuri.trading.engine import validation_run
    from nuri.trading.recommend import candidates

    root = reports.parent.parent
    monkeypatch.setattr(signals, "__file__", str(root / "nuri/api/routes/signals.py"))
    monkeypatch.setattr(candidates, "REPORT_DIR", reports)
    before = _tree(reports)
    previous = candidates._load_scorecard()
    assert signals.get_scorecard()["date"] == OLD_DAY

    def fail_publish(src, dst):
        raise OSError("publish failed")

    with monkeypatch.context() as patch:
        patch.setattr(validation_run.os, "replace", fail_publish)
        with pytest.raises(OSError, match="publish failed"):
            validation_run.run_validation()

    assert _tree(reports) == before
    assert not (reports / today_kst()).exists()
    assert memory._find_latest_csv("signal_results.csv") == reports / OLD_DAY / "signal_results.csv"
    assert candidates._load_scorecard() == previous
    assert signals.get_scorecard()["date"] == OLD_DAY
    assert not query("SELECT id FROM strategy_memory")
    assert validation_run.run_validation() > 0
    assert signals.get_scorecard()["date"] == today_kst()
    assert candidates._load_scorecard()[0]["gap_up"]["total_trades"] == 3


def test_commit_failure_restores_existing_directory(reports, backtests, monkeypatch):
    from contextlib import contextmanager

    from nuri.trading.engine import validation_run

    target = reports / today_kst()
    target.mkdir()
    (target / "chart.html").write_text("chart")
    before = _tree(reports)

    @contextmanager
    def fail_commit():
        with get_db() as conn:
            yield conn
            raise OSError("commit failed")

    monkeypatch.setattr(validation_run, "get_db", fail_commit)
    with pytest.raises(OSError, match="commit failed"):
        validation_run.run_validation()
    assert _tree(reports) == before
    assert not query("SELECT id FROM strategy_memory")


def test_full_refresh_replaces_only_today_signal_periods(reports, backtests, monkeypatch):
    from dataclasses import replace

    from nuri.api.routes.signals import _load_excess_snapshot
    from nuri.trading.engine import validation_run

    trades = [_trade(1, 2), replace(_trade(2, 1), signal_id="other")]
    monkeypatch.setattr(signal_backtest, "backtest_signals", lambda **kw: trades)
    validation_run.run_validation()
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO strategy_memory (snapshot_date,signal_id,regime,period,trades,win_rate) "
            "VALUES (?, 'gap_up', ?, 'all_time', 1, 1)",
            [(OLD_DAY, None), (today_kst(), "bull")],
        )
    trades.pop(0)
    validation_run.run_validation()
    assert set(_load_excess_snapshot()[1]) == {"other"}
    assert [d.signal_id for d in memory.detect_drift()] == ["other"]
    assert len(query("SELECT id FROM strategy_memory WHERE signal_id='gap_up'")) == 2
    memory.save_snapshot(results_csv=reports / OLD_DAY / "signal_results.csv")
    assert set(_load_excess_snapshot()[1]) == {"other", "gap_up"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("signal_id", None),
        ("signal_id", " "),
        ("entry_date", "bad"),
        ("entry_date", None),
        ("entry_date", (kst_now().date() + timedelta(days=10)).isoformat()),
        ("exit_date", "2000-01-01"),
        ("return_pct", None),
        ("return_pct", float("inf")),
        ("ticker", None),
    ],
)
def test_invalid_trade_aborts_whole_refresh(reports, backtests, monkeypatch, field, value):
    from nuri.trading.engine import validation_run

    validation_run.run_validation()
    before = _tree(reports)
    snapshots = query("SELECT * FROM strategy_memory")
    real = signal_backtest.main

    def corrupt(args):
        from pathlib import Path

        real(args)
        path = Path(args[-1]) / "signal_results.csv"
        frame = pd.read_csv(path).iloc[:2].copy()
        frame.loc[1, field] = value
        frame.to_csv(path, index=False)

    monkeypatch.setattr(signal_backtest, "main", corrupt)
    with pytest.raises(ValueError):
        validation_run.run_validation()
    assert _tree(reports) == before
    assert query("SELECT * FROM strategy_memory") == snapshots


def test_literal_na_ticker_survives_refresh_and_scorecard_readers(reports, backtests, monkeypatch):
    from dataclasses import replace

    from nuri.analysis import evidence_data
    from nuri.api.routes import signals
    from nuri.trading.engine import validation_run
    from nuri.trading.recommend import candidates

    trades = [replace(_trade(1, 2), ticker="NA"), replace(_trade(2, -1), ticker="0001")]
    monkeypatch.setattr(signal_backtest, "backtest_signals", lambda **kw: trades)
    monkeypatch.setattr(signals, "__file__", str(reports.parent.parent / "nuri/api/routes/signals.py"))
    for mod in (candidates, evidence_data):
        monkeypatch.setattr(mod, "REPORT_DIR", reports)
    assert validation_run.run_validation() > 0
    assert query("SELECT trades FROM strategy_memory WHERE regime IS NULL AND period='all_time'") == [{"trades": 2}]
    card = evidence_data.load_latest_scorecard()
    assert card is not None and card["ticker"].dropna().tolist() == ["NA", "0001"]
    rows = signals.get_scorecard()["scorecard"]
    assert isinstance(rows, list)
    assert [r["total_trades"] for r in rows] == [2]
    assert candidates._load_scorecard()[0]["gap_up"]["total_trades"] == 2
