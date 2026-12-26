"""Tests for nuri.trading.engine.memory.

Extracted from tests/test_trading_engine_all.py (refactor #157).
Source: test_engine.py, test_coverage_round10.py, test_coverage_round16.py,
test_coverage_round23.py.
"""

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd

from nuri.core.db import get_db


class TestMemory:
    """From test_engine.py."""

    def test_detect_drift_empty(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        drifts = detect_drift(db_path=db_path)
        assert drifts == []

    def test_snapshot_and_drift(self, db_path):
        from nuri.core.db import get_db
        from nuri.trading.engine.memory import detect_drift

        today = datetime.now().strftime("%Y-%m-%d")
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "rsi_oversold", None, "all_time", 100, 0.60, 2.0, 3.5),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "rsi_oversold", None, "recent_90d", 20, 0.35, 0.8, -1.2),
            )

        drifts = detect_drift(db_path=db_path)
        assert len(drifts) == 1
        assert drifts[0].signal_id == "rsi_oversold"
        assert drifts[0].status == "critical"


class TestLearningMemory:
    """From test_coverage_round10.py."""

    def test_save_snapshot(self, rich_db):
        from nuri.trading.engine.memory import save_snapshot

        count = save_snapshot()
        assert isinstance(count, int)

    def test_detect_drift(self, rich_db):
        from nuri.trading.engine.memory import detect_drift

        drifts = detect_drift()
        assert isinstance(drifts, list)

    def test_print_memory_status(self, rich_db, capsys):
        from nuri.trading.engine.memory import detect_drift, print_memory_status

        drifts = detect_drift()
        print_memory_status(drifts)
        assert len(capsys.readouterr().out) >= 0


class TestMemoryComputeStats:
    """From test_coverage_round16.py."""

    def test_all_positive_returns(self):
        from nuri.trading.engine.memory import _compute_stats

        df = pd.DataFrame({"return_pct": [5.0, 10.0, 3.0]})
        stats = _compute_stats(df)
        assert stats["trades"] == 3
        assert stats["win_rate"] == 1.0
        assert stats["profit_factor"] == 99.99

    def test_all_negative_returns(self):
        from nuri.trading.engine.memory import _compute_stats

        df = pd.DataFrame({"return_pct": [-5.0, -10.0, -3.0]})
        stats = _compute_stats(df)
        assert stats["win_rate"] == 0.0
        assert stats["avg_return"] < 0

    def test_mixed_returns(self):
        from nuri.trading.engine.memory import _compute_stats

        df = pd.DataFrame({"return_pct": [10.0, -5.0, 3.0, -2.0]})
        stats = _compute_stats(df)
        assert stats["trades"] == 4
        assert stats["win_rate"] == 0.5
        assert stats["profit_factor"] > 0


class TestMemoryFindCsv:
    """From test_coverage_round16.py."""

    def test_nonexistent_dir(self, monkeypatch):
        from nuri.trading.engine import memory as mem_mod

        monkeypatch.setattr(mem_mod, "REPORT_DIR", MagicMock(exists=MagicMock(return_value=False)))
        assert mem_mod._find_latest_csv("signal_results.csv") is None

    def test_dir_exists_no_csv(self, tmp_path, monkeypatch):
        from nuri.trading.engine import memory as mem_mod

        report_dir = tmp_path / "reports"
        report_dir.mkdir()
        (report_dir / "2025-01-01").mkdir()
        monkeypatch.setattr(mem_mod, "REPORT_DIR", report_dir)
        assert mem_mod._find_latest_csv("signal_results.csv") is None

    def test_dir_exists_with_csv(self, tmp_path, monkeypatch):
        from nuri.trading.engine import memory as mem_mod

        report_dir = tmp_path / "reports"
        report_dir.mkdir()
        day_dir = report_dir / "2025-03-20"
        day_dir.mkdir()
        csv_file = day_dir / "signal_results.csv"
        csv_file.write_text("signal_id,return_pct\nrsi_oversold,5.0")
        monkeypatch.setattr(mem_mod, "REPORT_DIR", report_dir)
        result = mem_mod._find_latest_csv("signal_results.csv")
        assert result is not None
        assert result.name == "signal_results.csv"


class TestMemoryPrintStatus:
    """From test_coverage_round16.py."""

    def test_empty_drifts(self, capsys):
        from nuri.trading.engine.memory import print_memory_status

        print_memory_status([])
        out = capsys.readouterr().out
        assert "학습 메모리 없음" in out

    def test_with_drifts(self, capsys):
        from nuri.trading.engine.memory import PerformanceDrift, print_memory_status

        drifts = [
            PerformanceDrift("rsi_oversold", None, 0.60, 0.30, -50.0, "critical", "승률 급락"),
            PerformanceDrift("macd_golden", None, 0.55, 0.65, 18.2, "improving", "승률 개선"),
            PerformanceDrift("bb_bounce", None, 0.50, 0.48, -4.0, "stable", "안정"),
        ]
        print_memory_status(drifts)
        out = capsys.readouterr().out
        assert "Signal" in out
        assert "rsi_oversold" in out
        assert "성과 하락 시그널 1개" in out


class TestMemorySaveSnapshotEmptyCsv:
    """From test_coverage_round16.py."""

    def test_empty_csv(self, rich_db, tmp_path, monkeypatch):
        from nuri.trading.engine import memory as mem_mod

        report_dir = tmp_path / "reports"
        report_dir.mkdir()
        day_dir = report_dir / "2026-01-01"
        day_dir.mkdir()
        (day_dir / "signal_results.csv").write_text("signal_id,return_pct,entry_date\n")
        monkeypatch.setattr(mem_mod, "REPORT_DIR", report_dir)
        count = mem_mod.save_snapshot(db_path=rich_db)
        assert count == 0


class TestMemoryDetectDriftMultipleStatuses:
    """From test_coverage_round16.py."""

    def test_four_statuses(self, rich_db):
        from nuri.trading.engine.memory import detect_drift

        today = datetime.now().strftime("%Y-%m-%d")
        with get_db(rich_db) as conn:
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_critical", None, "all_time", 100, 0.60, 2.0, 3.5),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_critical", None, "recent_90d", 20, 0.30, 0.8, -1.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_degrading", None, "all_time", 100, 0.60, 2.0, 3.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_degrading", None, "recent_90d", 20, 0.48, 1.2, 1.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_improving", None, "all_time", 100, 0.50, 1.5, 2.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_improving", None, "recent_90d", 20, 0.60, 2.5, 4.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_stable", None, "all_time", 100, 0.55, 1.7, 2.5),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (today, "sig_stable", None, "recent_90d", 20, 0.53, 1.6, 2.3),
            )

        drifts = detect_drift(db_path=rich_db)
        statuses = {d.signal_id: d.status for d in drifts}
        assert statuses["sig_critical"] == "critical"
        assert statuses["sig_degrading"] == "degrading"
        assert statuses["sig_improving"] == "improving"
        assert statuses["sig_stable"] == "stable"
        assert drifts[0].status == "critical"
        assert drifts[-1].status == "stable"


class TestMemory_R23:
    """From test_coverage_round23.py."""

    def test_save_snapshot_no_csv(self, db_path, monkeypatch):
        from nuri.trading.engine.memory import save_snapshot

        monkeypatch.setattr("nuri.trading.engine.memory._find_latest_csv", lambda fn: None)
        n = save_snapshot(db_path=db_path)
        assert n == 0

    def test_save_snapshot_empty_trades(self, db_path, monkeypatch, tmp_path):
        from nuri.trading.engine.memory import save_snapshot

        csv_path = tmp_path / "signal_results.csv"
        pd.DataFrame(columns=["signal_id", "entry_date", "return_pct"]).to_csv(csv_path, index=False)
        monkeypatch.setattr("nuri.trading.engine.memory._find_latest_csv", lambda fn: csv_path)

        n = save_snapshot(db_path=db_path)
        assert n == 0

    def test_save_snapshot_with_trades(self, db_path, monkeypatch, tmp_path):
        from nuri.trading.engine.memory import save_snapshot

        csv_path = tmp_path / "signal_results.csv"
        trades_df = pd.DataFrame(
            {
                "signal_id": ["rsi_oversold"] * 5 + ["macd_golden"] * 3,
                "entry_date": [(datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(8)],
                "return_pct": [3.0, -1.0, 5.0, 2.0, -2.0, 4.0, -1.0, 6.0],
            }
        )
        trades_df.to_csv(csv_path, index=False)
        monkeypatch.setattr("nuri.trading.engine.memory._find_latest_csv", lambda fn: csv_path)

        monkeypatch.setattr(
            "nuri.quant.regime.strategy_map.analyze_signal_by_regime",
            lambda **kw: (_ for _ in ()).throw(ImportError("no module")),
        )

        n = save_snapshot(db_path=db_path)
        assert n > 0

    def test_save_snapshot_with_cross_df(self, db_path, monkeypatch, tmp_path):
        from nuri.trading.engine.memory import save_snapshot

        csv_path = tmp_path / "signal_results.csv"
        trades_df = pd.DataFrame(
            {
                "signal_id": ["rsi_oversold"] * 3,
                "entry_date": ["2026-03-01", "2026-03-10", "2026-03-20"],
                "return_pct": [3.0, -1.0, 5.0],
            }
        )
        trades_df.to_csv(csv_path, index=False)
        monkeypatch.setattr("nuri.trading.engine.memory._find_latest_csv", lambda fn: csv_path)

        cross_df = pd.DataFrame(
            {
                "signal_id": ["rsi_oversold"],
                "regime": ["bull_low_vol"],
                "trades": [10],
                "win_rate": [0.65],
                "profit_factor": [2.1],
                "avg_return": [3.5],
            }
        )
        monkeypatch.setattr("nuri.quant.regime.strategy_map.analyze_signal_by_regime", lambda **kw: cross_df)

        n = save_snapshot(db_path=db_path)
        assert n > 0

    def test_detect_drift_no_data(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        drifts = detect_drift(db_path=db_path)
        assert drifts == []

    def test_detect_drift_with_data(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        today = datetime.now().strftime("%Y-%m-%d")
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'all_time', ?, ?, ?, ?)",
                (today, "rsi_oversold", 100, 0.70, 2.5, 3.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'recent_90d', ?, ?, ?, ?)",
                (today, "rsi_oversold", 20, 0.35, 0.8, -1.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'all_time', ?, ?, ?, ?)",
                (today, "macd_golden", 80, 0.55, 1.5, 2.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'recent_90d', ?, ?, ?, ?)",
                (today, "macd_golden", 15, 0.60, 1.6, 2.5),
            )

        drifts = detect_drift(db_path=db_path)
        assert len(drifts) >= 2
        rsi_drift = [d for d in drifts if d.signal_id == "rsi_oversold"]
        assert rsi_drift[0].status == "critical"
        macd_drift = [d for d in drifts if d.signal_id == "macd_golden"]
        assert macd_drift[0].status in ("stable", "improving")

    def test_print_memory_status_empty(self, capsys):
        from nuri.trading.engine.memory import print_memory_status

        print_memory_status([])
        captured = capsys.readouterr()
        assert "학습 메모리 없음" in captured.out

    def test_print_memory_status_with_drifts(self, capsys):
        from nuri.trading.engine.memory import PerformanceDrift, print_memory_status

        drifts = [
            PerformanceDrift(
                "rsi_oversold", None, 0.70, 0.35, -50.0, "critical", "승률 -50% 급락 (전체 70% → 최근 35%)"
            ),
            PerformanceDrift("macd_golden", None, 0.55, 0.60, 9.1, "stable", "승률 변화 +9.1% (안정)"),
        ]
        print_memory_status(drifts)
        captured = capsys.readouterr()
        assert "Performance Drift" in captured.out
        assert "성과 하락 시그널" in captured.out

    def test_detect_drift_degrading(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        today = datetime.now().strftime("%Y-%m-%d")
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'all_time', ?, ?, ?, ?)",
                (today, "bb_bounce", 50, 0.60, 1.8, 2.0),
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return) "
                "VALUES (?, ?, NULL, 'recent_90d', ?, ?, ?, ?)",
                (today, "bb_bounce", 10, 0.48, 1.0, 0.5),
            )

        drifts = detect_drift(db_path=db_path)
        bb_drift = [d for d in drifts if d.signal_id == "bb_bounce"]
        assert bb_drift[0].status == "degrading"

    def test_find_latest_csv_nonexistent(self):
        import nuri.trading.engine.memory as mem_mod
        from nuri.trading.engine.memory import _find_latest_csv

        original = mem_mod.REPORT_DIR
        mem_mod.REPORT_DIR = Path("/nonexistent/path")
        result = _find_latest_csv("signal_results.csv")
        mem_mod.REPORT_DIR = original
        assert result is None


def _insert_excess_pair(conn, snap, sig, all_x, recent_x, n, dates):
    """all_time/recent_90d 한 쌍 — 초과 승률은 %p 로 받아 비율로 저장 (None 이면 기준선 없음)."""
    sql = (
        "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, "
        "profit_factor, avg_return, excess_win_rate, baseline_trades, entry_dates) "
        "VALUES (?, ?, NULL, ?, ?, ?, 1.0, 0.0, ?, ?, ?)"
    )
    conn.execute(sql, (snap, sig, "all_time", 1000, 0.5, all_x / 100, 1000, 500))
    conn.execute(sql, (snap, sig, "recent_90d", n, 0.2, None if recent_x is None else recent_x / 100, n, dates))


class TestBaselineAdjustedDrift:
    """기준선 대비 초과 승률 변화(최근 90일 − 전체)로 판정 — 2026-12-20 승률 연구의 7개 시그널 표."""

    REPORT_TABLE = [
        # signal, 최근 n, 최근 진입일, 전체 초과 %p, 최근 초과 %p, 기대 상태
        ("gap_up", 128, 37, -0.2, -7.0, "stable"),
        ("bb_bounce", 32, 15, 13.8, -1.1, "degrading"),
        ("macd_bullish_turn", 37, 21, -1.2, -17.2, "critical"),
        # 연구는 보유기간을 10/15/20/30일 중 가까운 값으로 반올림했다. 구현은 실제 보유기간(상한 30일)을 써서
        # 같은 데이터에서 macd_golden 이 -21.9 → -38.4 (critical) 로 나온다. 여기서는 표의 입력으로 판정 규칙만 검증한다.
        ("macd_golden", 39, 22, -21.5, -32.5, "degrading"),
        ("rsi_oversold", 25, 11, 17.7, 2.1, "insufficient"),
        ("volume_spike", 18, 14, -1.9, 10.3, "insufficient"),
        ("volume_profile_resistance", 18, 17, 4.0, -24.6, "insufficient"),
    ]

    def test_reproduces_report_table(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            for sig, n, dates, all_x, recent_x, _ in self.REPORT_TABLE:
                _insert_excess_pair(conn, "2026-12-20", sig, all_x, recent_x, n, dates)

        drifts = {d.signal_id: d for d in detect_drift(db_path=db_path)}
        assert {s: d.status for s, d in drifts.items()} == {row[0]: row[5] for row in self.REPORT_TABLE}
        assert drifts["gap_up"].drift_pct == -6.8
        assert drifts["bb_bounce"].drift_pct == -14.9
        assert drifts["macd_bullish_turn"].recent_excess == -17.2
        # 원시 승률은 판정에 쓰지 않고 표시용으로만 남는다
        assert drifts["gap_up"].all_time_wr == 0.5 and drifts["gap_up"].recent_wr == 0.2

    def test_floor_holds_judgement(self, db_path):
        """하한(n≥30 그리고 진입일≥15) 미달은 변화가 커도 판정 보류, 경계값은 판정."""
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            _insert_excess_pair(conn, "2026-12-20", "few_trades", 10.0, -20.0, 29, 20)
            _insert_excess_pair(conn, "2026-12-20", "few_dates", 10.0, -20.0, 100, 14)
            _insert_excess_pair(conn, "2026-12-20", "at_floor", 10.0, -20.0, 30, 15)

        drifts = {d.signal_id: d for d in detect_drift(db_path=db_path)}
        assert drifts["few_trades"].status == "insufficient"
        assert drifts["few_dates"].status == "insufficient"
        assert "판정 보류" in drifts["few_dates"].detail
        assert drifts["at_floor"].status == "critical"
        assert drifts["at_floor"].recent_trades == 30 and drifts["at_floor"].recent_entry_dates == 15

    def test_improving_threshold(self, db_path):
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            _insert_excess_pair(conn, "2026-12-20", "up", 0.0, 8.0, 40, 20)
            _insert_excess_pair(conn, "2026-12-20", "flat", 0.0, 7.5, 40, 20)

        drifts = {d.signal_id: d.status for d in detect_drift(db_path=db_path)}
        assert drifts == {"up": "improving", "flat": "stable"}

    def test_threshold_uses_unrounded_change(self, db_path):
        """-15.04%p 는 표시상 -15.0 이지만 critical — 반올림이 등급을 바꾸지 않는다."""
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            _insert_excess_pair(conn, "2026-12-20", "edge", 0.0, -15.04, 40, 20)

        [drift] = detect_drift(db_path=db_path)
        assert drift.status == "critical"
        assert drift.drift_pct == -15.0

    def test_floor_counts_only_trades_with_baseline(self, db_path):
        """최근 거래가 많아도 기준선 있는 거래가 하한 미달이면 보류 — 초과 승률이 그 거래들로만 계산된다."""
        from nuri.core.db import query
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            _insert_excess_pair(conn, "2026-12-20", "thin", 10.0, -40.0, 1, 1)
            conn.execute("UPDATE strategy_memory SET trades = 30 WHERE period = 'recent_90d'")
            _insert_excess_pair(conn, "2026-12-20", "no_baseline", 10.0, None, 0, 0)
        assert (
            query("SELECT MAX(trades) AS t FROM strategy_memory WHERE period = 'recent_90d'", db_path=db_path)[0]["t"]
            == 30
        )

        drifts = {d.signal_id: d for d in detect_drift(db_path=db_path)}
        assert drifts["thin"].status == "insufficient"
        assert drifts["thin"].recent_trades == 1
        # 기준선을 계산했는데 하나도 없으면 옛 규칙이 아니라 판정 보류
        assert drifts["no_baseline"].status == "insufficient"
        assert drifts["no_baseline"].drift_pct == 0.0

    def test_same_day_rerun_newest_rows_win(self, db_path):
        """regime 이 NULL 인 행은 UNIQUE 가 중복을 못 막는다 — 같은 날 재실행이면 가장 새 행으로 판정."""
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            _insert_excess_pair(conn, "2026-12-20", "gap_up", 0.0, -30.0, 40, 20)
            _insert_excess_pair(conn, "2026-12-20", "gap_up", 0.0, -1.0, 40, 20)

        [drift] = detect_drift(db_path=db_path)
        assert drift.status == "stable"

    def test_snapshot_without_baseline_uses_legacy_rule(self, db_path):
        """기준선 열이 비어 있는 옛 스냅샷은 다음 재검증까지 상대 변화 규칙 — 배포 직후 drift 가 꺼지지 않는다."""
        from nuri.trading.engine.memory import detect_drift

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate) "
                "VALUES ('2026-12-20', 'gap_up', NULL, 'all_time', 1000, 0.535)"
            )
            # 최근 행만 기준선이 있어도 쌍이 안 맞으면 옛 규칙
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, "
                "excess_win_rate, entry_dates) VALUES ('2026-12-20', 'gap_up', NULL, 'recent_90d', 128, 0.266, -0.07, 37)"
            )

        [drift] = detect_drift(db_path=db_path)
        assert drift.status == "critical"
        assert drift.drift_pct == -50.3
        assert drift.all_time_excess is None


class TestBaselineWinProb:
    """기준선 = 같은 종목, 진입일 앞뒤 30거래일의 모든 날에 같은 보유기간으로 진입했을 때 이긴 비율."""

    @staticmethod
    def _seed(db_path, closes):
        start = datetime(2025, 1, 1)
        with get_db(db_path) as conn:
            conn.executemany(
                "INSERT INTO prices (ticker, date, close) VALUES ('TEST', ?, ?)",
                [((start + timedelta(days=i)).strftime("%Y-%m-%d"), c) for i, c in enumerate(closes)],
            )
        return [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(len(closes))]

    def test_direction_and_window(self, db_path):
        from nuri.trading.engine.memory import _baseline_win_prob

        # 0..99 상승, 100..199 하락
        dates = self._seed(db_path, [100 + i for i in range(100)] + [199 - i for i in range(100)])
        trades = pd.DataFrame(
            {
                "signal_id": ["gap_up", "gap_up", "gap_down", "gap_up", "gap_up"],
                "ticker": ["TEST", "TEST", "TEST", "TEST", "NOPRICE"],
                "entry_date": [dates[10], dates[150], dates[10], "2030-01-01", dates[10]],
                "holding_days": [5, 5, 5, 5, 5],
            }
        )
        base = _baseline_win_prob(trades, db_path=db_path)
        assert base[0] == 1.0  # 상승 구간 한가운데 BUY — 창 안의 모든 날이 이김
        assert base[1] == 0.0  # 하락 구간 BUY
        assert base[2] == 0.0  # SELL 시그널은 하락이 이김 → 상승 구간에서 0
        assert pd.isna(base[3])  # 가격 없는 날짜
        assert pd.isna(base[4])  # 가격 없는 종목

    def test_window_mixes_regimes(self, db_path):
        from nuri.trading.engine.memory import _baseline_win_prob

        dates = self._seed(db_path, [100 + i for i in range(100)] + [199 - i for i in range(100)])
        trades = pd.DataFrame(
            {"signal_id": ["gap_up"], "ticker": ["TEST"], "entry_date": [dates[99]], "holding_days": [1]}
        )
        # 창 69..129: f1 양수는 69..98 (30일) / 61일
        assert _baseline_win_prob(trades, db_path=db_path)[0] == 30 / 61

    def test_bad_holding_days_skip_only_that_trade(self, db_path):
        """보유기간 NaN·inf 한 행이 전체 기준선 계산을 깨지 않는다 — 그 거래만 NaN."""
        from nuri.trading.engine.memory import _baseline_win_prob

        dates = self._seed(db_path, [100 + i for i in range(100)])
        trades = pd.DataFrame(
            {
                "signal_id": ["gap_up"] * 3,
                "ticker": ["TEST"] * 3,
                "entry_date": [dates[10]] * 3,
                "holding_days": [5, float("nan"), float("inf")],
            }
        )
        base = _baseline_win_prob(trades, db_path=db_path)
        assert base[0] == 1.0
        assert pd.isna(base[1])
        assert pd.isna(base[2])

    def test_missing_columns_give_nan(self, db_path):
        from nuri.trading.engine.memory import _baseline_win_prob

        trades = pd.DataFrame({"signal_id": ["gap_up"], "entry_date": ["2025-01-01"], "return_pct": [1.0]})
        assert _baseline_win_prob(trades, db_path=db_path).isna().all()

    def test_snapshot_stores_excess_and_entry_dates(self, db_path, tmp_path):
        from nuri.core.db import query
        from nuri.trading.engine.memory import save_snapshot

        dates = self._seed(db_path, [100 + i for i in range(100)])
        csv_path = tmp_path / "signal_results.csv"
        pd.DataFrame(
            {
                "signal_id": ["gap_up"] * 4,
                "ticker": ["TEST"] * 4,
                "entry_date": [dates[20], dates[20], dates[40], dates[60]],
                "holding_days": [5] * 4,
                "return_pct": [2.0, -1.0, 3.0, -2.0],
            }
        ).to_csv(csv_path, index=False)

        assert save_snapshot(db_path=db_path, results_csv=csv_path) > 0
        [row] = query(
            "SELECT excess_win_rate, entry_dates FROM strategy_memory WHERE period = 'all_time' AND regime IS NULL",
            db_path=db_path,
        )
        # 승률 2/4 − 기준선 1.0 (계속 상승)
        assert row["excess_win_rate"] == -0.5
        assert row["entry_dates"] == 3

    def test_snapshot_survives_baseline_failure(self, db_path, tmp_path, monkeypatch):
        """기준선 계산이 실패해도 스냅샷은 저장되고, 기준선 열이 비어 기존 규칙으로 판정된다."""
        from nuri.core.db import query
        from nuri.trading.engine import memory as mem_mod

        def boom(*args, **kwargs):
            raise RuntimeError("prices unavailable")

        monkeypatch.setattr(mem_mod, "_baseline_win_prob", boom)
        csv_path = tmp_path / "signal_results.csv"
        pd.DataFrame(
            {
                "signal_id": ["gap_up"],
                "ticker": ["TEST"],
                "entry_date": ["2025-01-02"],
                "holding_days": [5],
                "return_pct": [1.0],
            }
        ).to_csv(csv_path, index=False)

        assert mem_mod.save_snapshot(db_path=db_path, results_csv=csv_path) > 0
        [row] = query(
            "SELECT excess_win_rate, baseline_trades, entry_dates FROM strategy_memory "
            "WHERE period = 'all_time' AND regime IS NULL",
            db_path=db_path,
        )
        assert row == {"excess_win_rate": None, "baseline_trades": None, "entry_dates": None}

    def test_numeric_ticker_keeps_leading_zeros(self, db_path, tmp_path):
        """숫자로만 된 종목 코드가 CSV 에서 정수로 읽히면 가격과 이어지지 않는다."""
        from nuri.core.db import query
        from nuri.trading.engine.memory import save_snapshot

        start = datetime(2025, 1, 1)
        dates = [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(40)]
        with get_db(db_path) as conn:
            conn.executemany(
                "INSERT INTO prices (ticker, date, close) VALUES ('000001', ?, ?)",
                [(d, 100 + i) for i, d in enumerate(dates)],
            )
        csv_path = tmp_path / "signal_results.csv"
        pd.DataFrame(
            {
                "signal_id": ["gap_up"],
                "ticker": ["000001"],
                "entry_date": [dates[10]],
                "holding_days": [5],
                "return_pct": [1.0],
            }
        ).to_csv(csv_path, index=False)

        save_snapshot(db_path=db_path, results_csv=csv_path)
        [row] = query(
            "SELECT baseline_trades FROM strategy_memory WHERE period = 'all_time' AND regime IS NULL",
            db_path=db_path,
        )
        assert row["baseline_trades"] == 1


def test_newer_regime_only_rows_do_not_hide_drift(db_path):
    from nuri.trading.engine.memory import detect_drift

    with get_db(db_path) as conn:
        _insert_excess_pair(conn, "2026-12-20", "gap_up", 0, -30, 40, 20)
        conn.execute(
            "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate) "
            "VALUES ('2026-12-21', 'agent_accuracy', 'all', 'all_time', 100, 0.5)"
        )
    assert [d.status for d in detect_drift(db_path)] == ["critical"]
