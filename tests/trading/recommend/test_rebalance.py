"""Tests for rebalance — split from test_trading_recommend_all.py."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from nuri.core.db import get_db, init_db, query, upsert_macro, upsert_portfolio, upsert_prices
from nuri.core.timezone import kst_now, today_kst
from tests.trading.recommend._helpers import (  # noqa: F401
    _seed_estimates_nm,
    _seed_fundamentals_nm,
    _seed_macro_r23,
    _seed_portfolio_nm,
    _seed_portfolio_r23,
    _seed_prices_nm,
    _seed_prices_r23,
    _seed_recommendation,
)


class TestSectorClassify:
    """From test_recommend.py."""

    def test_growth_sectors(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Technology") == "growth"
        assert classify_sector("EV") == "growth"
        assert classify_sector("Semiconductor") == "growth"

    def test_defensive_sectors(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Health Care") == "defensive"
        assert classify_sector("Utilities") == "defensive"
        assert classify_sector("Consumer Staples") == "defensive"

    def test_neutral_sectors(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Finance") == "neutral"
        assert classify_sector("") == "neutral"
        assert classify_sector("Unknown") == "neutral"


class TestClassifySector:
    """From test_rebalance_regime.py."""

    def test_defensive_keywords(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Health Care") == "defensive"
        assert classify_sector("Utilities") == "defensive"
        assert classify_sector("Real Estate") == "defensive"
        assert classify_sector("Pharma") == "defensive"
        assert classify_sector("Defense") == "defensive"

    def test_growth_keywords(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Technology") == "growth"
        assert classify_sector("AI/Cloud") == "growth"
        assert classify_sector("Semiconductor") == "growth"
        assert classify_sector("EV") == "growth"
        assert classify_sector("Software") == "growth"

    def test_neutral(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Finance") == "neutral"
        assert classify_sector("") == "neutral"
        assert classify_sector("Unknown") == "neutral"

    def test_case_insensitive(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("TECHNOLOGY") == "growth"
        assert classify_sector("health care") == "defensive"


class TestSectorClassification:
    """From test_regime.py."""

    def testclassify_sector(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Technology") == "growth"
        assert classify_sector("EV") == "growth"
        assert classify_sector("AI/Cloud") == "growth"
        assert classify_sector("Consumer Staples") == "defensive"
        assert classify_sector("Health Care") == "defensive"
        assert classify_sector("Utilities") == "defensive"
        assert classify_sector("Finance") == "neutral"
        assert classify_sector("") == "neutral"
        assert classify_sector("Semiconductor") == "growth"


class TestRebalanceAction:
    """From test_rebalance_regime.py."""

    def test_create(self):
        from nuri.trading.recommend.rebalance import RebalanceAction

        a = RebalanceAction(
            ticker="AAPL",
            sector="Technology",
            action="BUY",
            current_weight=5.0,
            target_weight=10.0,
            trade_value=5000,
            signals=["rsi_oversold(BUY)"],
            regime_note="[bull_strong]",
        )
        assert a.action == "BUY"
        assert a.trade_value == 5000

    def test_hold_action(self):
        from nuri.trading.recommend.rebalance import RebalanceAction

        a = RebalanceAction(
            ticker="MSFT",
            sector="Software",
            action="HOLD",
            current_weight=10.0,
            target_weight=10.0,
            trade_value=0,
            signals=[],
            regime_note="[bull_strong]",
        )
        assert a.action == "HOLD"


class TestCashTargets:
    """From test_rebalance_regime.py."""

    def test_values(self):
        from nuri.trading.recommend.rebalance import CASH_TARGETS

        assert CASH_TARGETS["aggressive"] == 0.0
        assert CASH_TARGETS["minimal"] == 0.40
        assert CASH_TARGETS["defensive"] == 0.20
        assert CASH_TARGETS["normal"] == 0.05


class TestPrintRebalance:
    """From test_rebalance_regime.py."""

    def test_empty(self, capsys):
        from nuri.trading.recommend.rebalance import print_rebalance

        print_rebalance([])
        output = capsys.readouterr().out
        assert "없음" in output

    def test_with_actions(self, capsys):
        from nuri.trading.recommend.rebalance import RebalanceAction, print_rebalance

        actions = [
            RebalanceAction("AAPL", "Technology", "BUY", 5.0, 10.0, 5000, ["rsi(BUY)"], "[bull_strong]"),
            RebalanceAction("MSFT", "Software", "HOLD", 10.0, 10.0, 0, [], "[bull_strong]"),
        ]
        print_rebalance(actions)
        output = capsys.readouterr().out
        assert "AAPL" in output
        assert "Rebalancing" in output

    def test_all_hold(self, capsys):
        from nuri.trading.recommend.rebalance import RebalanceAction, print_rebalance

        actions = [
            RebalanceAction("AAPL", "Technology", "HOLD", 10.0, 10.0, 0, [], "[bull]"),
        ]
        print_rebalance(actions)
        output = capsys.readouterr().out
        assert "불필요" in output


class TestRebalanceDeep:
    """From test_coverage_round7.py."""

    def test_regime_aware_rebalance(self, rich_db):
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        result = regime_aware_rebalance()
        assert isinstance(result, list)


class TestRebalanceRegimeAware:
    """From test_coverage_round8.py."""

    def test_with_gate_open(self, rich_db):
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        with patch("nuri.trading.engine.gate.check_gate") as mock_gate:
            mock_gate.return_value = {"status": "OPEN"}
            result = regime_aware_rebalance()
        assert isinstance(result, list)


class TestRebalance_R23:
    """From test_coverage_round23.py."""

    def test_classify_sector_defensive(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Health Care") == "defensive"
        assert classify_sector("Utilities") == "defensive"
        assert classify_sector("") == "neutral"
        assert classify_sector("Finance") == "neutral"

    def test_classify_sector_growth(self):
        from nuri.core.sectors import classify_sector

        assert classify_sector("Technology") == "growth"
        assert classify_sector("AI/Cloud") == "growth"
        assert classify_sector("Semiconductor") == "growth"

    def test_regime_aware_rebalance_with_mocks(self, db_path, monkeypatch):
        """Full rebalance flow with mocked dependencies."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        @dataclass
        class MockGateResult:
            ready: bool = False
            conditions: list | None = None

            def __post_init__(self):
                if self.conditions is None:
                    self.conditions = []

        @dataclass
        class MockGateCond:
            id: str = "test"
            passed: bool = False

        @dataclass
        class MockRegime:
            regime: str = "bear_high_vol"

        @dataclass
        class MockStrategy:
            position_sizing: str = "minimal"

        base_df = pd.DataFrame(
            {
                "ticker": ["AAPL", "MSFT", "JNJ"],
                "sector": ["Technology", "Technology", "Health"],
                "current_weight": [30.0, 25.0, 15.0],
                "optimal_weight": [20.0, 18.0, 22.0],
                "trade_value_usd": [-5000, -3500, 3500],
                "action": ["SELL", "REDUCE", "BUY"],
            }
        )

        monkeypatch.setattr(
            "nuri.trading.engine.gate.check_gate",
            lambda *a, **kw: MockGateResult(ready=False, conditions=[MockGateCond(id="prices_data", passed=False)]),
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: MockRegime())
        monkeypatch.setattr("nuri.quant.regime.strategy_map.map_regime_to_strategy", lambda *a, **kw: MockStrategy())
        monkeypatch.setattr("nuri.trading.recommend.candidates.screen_candidates", lambda **kw: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda *a, **kw: [])

        actions = regime_aware_rebalance(method="rp", db_path=db_path)
        assert len(actions) == 3
        jnj = [a for a in actions if a.ticker == "JNJ"][0]
        assert jnj.action == "HOLD"

    def test_regime_aware_rebalance_with_conflicts(self, db_path, monkeypatch):
        """Conflict tickers forced HOLD."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        @dataclass
        class MockRegime:
            regime: str = "bull_low_vol"

        @dataclass
        class MockStrategy:
            position_sizing: str = "normal"

        base_df = pd.DataFrame(
            {
                "ticker": ["AAPL"],
                "sector": ["Technology"],
                "current_weight": [10.0],
                "optimal_weight": [20.0],
                "trade_value_usd": [5000],
                "action": ["BUY"],
            }
        )

        @dataclass
        class MockConflict:
            ticker: str = "AAPL"
            conflict_type: str = "direction_conflict"
            severity: str = "high"

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: MockRegime())
        monkeypatch.setattr("nuri.quant.regime.strategy_map.map_regime_to_strategy", lambda *a, **kw: MockStrategy())
        monkeypatch.setattr("nuri.trading.recommend.candidates.screen_candidates", lambda **kw: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda *a, **kw: [MockConflict()])

        actions = regime_aware_rebalance(db_path=db_path)
        assert actions[0].action == "HOLD"
        assert "충돌" in actions[0].regime_note

    def test_rebalance_empty_base(self, db_path, monkeypatch):
        """Empty base_df returns empty list."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: pd.DataFrame())
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: None)

        actions = regime_aware_rebalance(db_path=db_path)
        assert actions == []

    def test_print_rebalance_no_actions(self, capsys):
        """Print empty rebalance."""
        from nuri.trading.recommend.rebalance import print_rebalance

        print_rebalance([])
        captured = capsys.readouterr()
        assert "리밸런싱 데이터 없음" in captured.out

    def test_print_rebalance_with_actions(self, capsys):
        """Print with actionable items."""
        from nuri.trading.recommend.rebalance import RebalanceAction, print_rebalance

        actions = [
            RebalanceAction("AAPL", "Tech", "SELL", 30.0, 20.0, -5000.0, ["signal1"], "[bear_high_vol]"),
            RebalanceAction("MSFT", "Tech", "HOLD", 15.0, 15.0, 0.0, [], "[bear_high_vol]"),
        ]
        print_rebalance(actions)
        captured = capsys.readouterr()
        assert "AAPL" in captured.out
        assert "HOLD: MSFT" in captured.out

    def test_defensive_sector_tilt(self, db_path, monkeypatch):
        """Defensive sector tilt in minimal regime."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        @dataclass
        class MockRegime:
            regime: str = "bear_high_vol"

        @dataclass
        class MockStrategy:
            position_sizing: str = "defensive"

        base_df = pd.DataFrame(
            {
                "ticker": ["JNJ", "NVDA"],
                "sector": ["Health Care", "Semiconductor"],
                "current_weight": [10.0, 10.0],
                "optimal_weight": [10.0, 10.0],
                "trade_value_usd": [0, 0],
                "action": ["HOLD", "HOLD"],
            }
        )

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: MockRegime())
        monkeypatch.setattr("nuri.quant.regime.strategy_map.map_regime_to_strategy", lambda *a, **kw: MockStrategy())
        monkeypatch.setattr("nuri.trading.recommend.candidates.screen_candidates", lambda **kw: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda *a, **kw: [])

        actions = regime_aware_rebalance(db_path=db_path)
        assert len(actions) == 2

    def test_hold_action_small_diff(self, db_path, monkeypatch):
        """Small weight difference -> HOLD."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        @dataclass
        class MockRegime:
            regime: str = "sideways_low_vol"

        @dataclass
        class MockStrategy:
            position_sizing: str = "normal"

        base_df = pd.DataFrame(
            {
                "ticker": ["AAPL"],
                "sector": ["Technology"],
                "current_weight": [15.0],
                "optimal_weight": [15.5],
                "trade_value_usd": [200],
                "action": ["BUY"],
            }
        )

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: MockRegime())
        monkeypatch.setattr("nuri.quant.regime.strategy_map.map_regime_to_strategy", lambda *a, **kw: MockStrategy())
        monkeypatch.setattr("nuri.trading.recommend.candidates.screen_candidates", lambda **kw: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda *a, **kw: [])

        actions = regime_aware_rebalance(db_path=db_path)
        assert actions[0].action == "HOLD"

    def test_rebalance_screen_exception(self, db_path, monkeypatch):
        """Screen candidates throws but rebalance continues."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        @dataclass
        class MockRegime:
            regime: str = "bull_low_vol"

        @dataclass
        class MockStrategy:
            position_sizing: str = "normal"

        base_df = pd.DataFrame(
            {
                "ticker": ["AAPL"],
                "sector": ["Technology"],
                "current_weight": [10.0],
                "optimal_weight": [20.0],
                "trade_value_usd": [5000],
                "action": ["BUY"],
            }
        )

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", lambda **kw: MockRegime())
        monkeypatch.setattr("nuri.quant.regime.strategy_map.map_regime_to_strategy", lambda *a, **kw: MockStrategy())
        monkeypatch.setattr(
            "nuri.trading.recommend.candidates.screen_candidates",
            lambda **kw: (_ for _ in ()).throw(RuntimeError("fail")),
        )

        actions = regime_aware_rebalance(db_path=db_path)
        assert len(actions) == 1
        assert actions[0].action == "BUY"


class TestRebalanceBugFixes:
    """회귀 테스트: trade_value 100x 팽창, db_path 전달, action-axis 보존."""

    @staticmethod
    def _mock_regime_and_deps(monkeypatch, position_sizing: str = "aggressive", regime_name: str = "bull_low_vol"):
        from types import SimpleNamespace

        monkeypatch.setattr(
            "nuri.quant.regime.classifier.classify_regime",
            lambda **kw: SimpleNamespace(regime=regime_name),
        )
        monkeypatch.setattr(
            "nuri.quant.regime.strategy_map.map_regime_to_strategy",
            lambda *a, **kw: SimpleNamespace(position_sizing=position_sizing),
        )
        monkeypatch.setattr("nuri.trading.recommend.candidates.screen_candidates", lambda **kw: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda *a, **kw: [])

    def test_trade_value_uses_db_portfolio_total_without_100x_inflation(self, db_path, monkeypatch):
        """포트폴리오 총액 $100,000 에서 비중 -10% 축소 → trade_value == -10000.0."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        upsert_portfolio(
            [
                {
                    "account": "main",
                    "ticker": "TST_A",
                    "quantity": 1000,
                    "avg_price": 100.0,
                    "currency": "USD",
                    "sector": "Technology",
                }
            ],
            db_path,
        )
        _seed_prices_r23(db_path, "TST_A", 100.0)

        base_df = pd.DataFrame(
            {
                "ticker": ["TST_A"],
                "sector": ["Technology"],
                "current_weight": [30.0],
                "optimal_weight": [20.0],
                "trade_value_usd": [-10000.0],
                "action": ["SELL"],
            }
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        self._mock_regime_and_deps(monkeypatch, position_sizing="aggressive")

        (act,) = regime_aware_rebalance(method="rp", db_path=db_path)
        assert act.trade_value == -10000.0
        assert act.action == "TRIM"
        assert act.portfolio_action == "TRIM"

    def test_trade_value_uses_value_usd_column_when_present(self, db_path, monkeypatch):
        """base_df 에 value_usd 컬럼이 있으면 합계로 포트폴리오 총액 계산."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        base_df = pd.DataFrame(
            {
                "ticker": ["TST_A", "TST_B"],
                "sector": ["Technology", "Finance"],
                "current_weight": [60.0, 40.0],
                "optimal_weight": [50.0, 50.0],
                "value_usd": [60000.0, 40000.0],
                "trade_value_usd": [-10000.0, 10000.0],
                "action": ["SELL", "BUY"],
            }
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        self._mock_regime_and_deps(monkeypatch, position_sizing="aggressive")

        actions = {a.ticker: a for a in regime_aware_rebalance(method="rp", db_path=db_path)}
        assert actions["TST_A"].trade_value == -10000.0
        assert actions["TST_B"].trade_value == 10000.0

    @pytest.mark.parametrize("missing", ["optimizer_value", "held_price"])
    def test_incomplete_portfolio_never_produces_trade_amounts(self, db_path, monkeypatch, missing):
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        base = pd.DataFrame(
            {
                "ticker": ["SYN_A", "SYN_B"],
                "sector": ["Technology", "Finance"],
                "current_weight": [60.0, 40.0],
                "optimal_weight": [50.0, 50.0],
                "trade_value_usd": [-1000, 1000],
                "action": ["SELL", "BUY"],
            }
        )
        if missing == "optimizer_value":
            base["value_usd"] = [6000, np.nan]
        else:
            with get_db(db_path) as conn:
                conn.executemany(
                    "INSERT INTO portfolio(account,ticker,quantity,currency) VALUES ('Alpha',?,1,'USD')",
                    [("SYN_A",), ("SYN_B",)],
                )
                conn.execute("INSERT INTO prices(ticker,date,close) VALUES ('SYN_A','2025-01-01',6000)")
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base)
        self._mock_regime_and_deps(monkeypatch)
        assert regime_aware_rebalance(db_path=db_path) == []

    def test_trade_value_falls_through_when_value_usd_is_zero(self, db_path, monkeypatch):
        """value_usd 컬럼 합이 0이면 DB/역산 경로로 폴백한다."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        base_df = pd.DataFrame(
            {
                "ticker": ["TST_A"],
                "sector": ["Technology"],
                "current_weight": [30.0],
                "optimal_weight": [20.0],
                "value_usd": [0.0],
                "trade_value_usd": [-5000.0],
                "action": ["SELL"],
            }
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        self._mock_regime_and_deps(monkeypatch, position_sizing="aggressive")

        (act,) = regime_aware_rebalance(method="rp", db_path=db_path)
        assert act.trade_value == -5000.0

    def test_trade_value_infers_total_when_db_empty(self, db_path, monkeypatch):
        """DB 미시드 시 base_df 의 trade_value_usd / (opt_w - cur_w) 로 총액 역산."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        base_df = pd.DataFrame(
            {
                "ticker": ["TST_A"],
                "sector": ["Technology"],
                "current_weight": [30.0],
                "optimal_weight": [20.0],
                "trade_value_usd": [-5000.0],
                "action": ["SELL"],
            }
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        self._mock_regime_and_deps(monkeypatch, position_sizing="aggressive")

        (act,) = regime_aware_rebalance(method="rp", db_path=db_path)
        assert act.trade_value == -5000.0

    def test_action_axis_mapping_for_trim_reduce_buy_hold(self, db_path, monkeypatch):
        """비중 축소는 TRIM/REDUCE + portfolio_action='TRIM', 확대는 BUY + 'REBALANCE'."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        base_df = pd.DataFrame(
            {
                "ticker": ["T_TRIM", "T_RED", "T_BUY", "T_HOLD"],
                "sector": ["Finance"] * 4,
                "current_weight": [30.0, 20.0, 10.0, 15.0],
                "optimal_weight": [20.0, 16.5, 20.0, 15.5],
                "trade_value_usd": [-10000.0, -3500.0, 10000.0, 500.0],
                "action": ["SELL", "SELL", "BUY", "HOLD"],
            }
        )
        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", lambda **kw: base_df)
        self._mock_regime_and_deps(monkeypatch, position_sizing="aggressive")

        by_ticker = {a.ticker: a for a in regime_aware_rebalance(method="rp", db_path=db_path)}
        assert by_ticker["T_TRIM"].action == "TRIM"
        assert by_ticker["T_TRIM"].portfolio_action == "TRIM"
        assert by_ticker["T_RED"].action == "REDUCE"
        assert by_ticker["T_RED"].portfolio_action == "TRIM"
        assert by_ticker["T_BUY"].action == "BUY"
        assert by_ticker["T_BUY"].portfolio_action == "REBALANCE"
        assert by_ticker["T_HOLD"].action == "HOLD"
        assert by_ticker["T_HOLD"].portfolio_action is None

    def test_db_path_forwarded_when_analyze_rebalance_accepts_it(self, db_path, monkeypatch):
        """analyze_rebalance 가 db_path 를 받으면 그대로 전달한다."""
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        captured: dict = {}

        def _fake_analyze(method: str = "mvo", db_path=None):
            captured["method"] = method
            captured["db_path"] = db_path
            return pd.DataFrame()

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", _fake_analyze)
        assert regime_aware_rebalance(method="rp", db_path=db_path) == []
        assert captured == {"method": "rp", "db_path": db_path}

    def test_explicit_db_path_does_not_replace_process_default(self, db_path, monkeypatch):
        """분석 중에도 다른 요청이 사용하는 프로세스의 DB_PATH는 유지된다."""
        import nuri.core.db as db_mod
        from nuri.trading.recommend.rebalance import regime_aware_rebalance

        original_db_path = db_mod.DB_PATH
        captured: dict = {}

        def _fake_analyze(method: str = "mvo", db_path=None):
            captured["requested"] = db_path
            captured["seen_db_path"] = db_mod.DB_PATH
            return pd.DataFrame()

        monkeypatch.setattr("nuri.analysis.rebalance.analyze_rebalance", _fake_analyze)
        assert regime_aware_rebalance(method="rp", db_path=db_path) == []
        assert captured["requested"] == db_path
        assert captured["seen_db_path"] == original_db_path
        assert db_mod.DB_PATH == original_db_path
