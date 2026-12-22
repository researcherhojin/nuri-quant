# cspell:ignore noact LOWTR SELLT SELLOK nondir lowsev
"""screen_candidates main flow — Issue #616 Phase 3-B3.

candidates.py 의 main loop / drift / catalyst / conflict / scorecard-stale 분기 닫음.
helpers (3-B2 PR #635) / print_candidates (3-B4 다음 PR) 와 분리.

| line | branch / stmt | trigger |
|---|---|---|
| 218 | `len(df) < 50: continue` | ticker 가격 < 50 rows |
| 239 | `not is_actionable: continue` | mock is_actionable False |
| 263 | `total_trades < MIN: tier=ADVISORY` | scorecard total_trades=5 |
| 277-283 | SELL with no catalyst → downgrade | has_recent_catalyst=(False, ...) |
| 358-359 | `if drift_status in DRIFT_MULT:` 적용 | drift_status="critical" |
| 368 | catalyst-induced advisory note | SELL 다운그레이드 후 notes |
| 370 | low-sample advisory note | total_trades 부족 |
| 374 | scorecard stale note | age_days > 7 |
| 380 | drift critical/degrading note | drift_status critical |
| 409→408 | non-direction_conflict skip | conflict_type 다른 값 |
| 418→424 | sev != "high" skip discount | sev="medium" |
| 427-428 | detect_conflicts 예외 흡수 | mock raise |

Skip (dead-by-design — 별도 simplify issue 후보):
- 439→435, 447→443: candidate.scoring_detail 항상 dict (None 분기 unreachable)
- 424→413: 단일 candidate 만 있을 때 next-iteration 분기 (test 작성에 비해 의미 낮음)
"""

from __future__ import annotations

from dataclasses import asdict
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from nuri.core.db import init_db, upsert_portfolio, upsert_prices
from nuri.quant.validation import signal_backtest
from nuri.trading.recommend import candidates as candidates_mod


def _seed_minimal_ticker(db_path, ticker, n_days=100):
    """ticker 1개에 n_days 가격 + portfolio 삽입."""
    upsert_portfolio(
        [
            {
                "account": "test",
                "ticker": ticker,
                "quantity": 10,
                "avg_price": 100,
                "currency": "USD",
                "sector": "Tech",
            }
        ],
        db_path,
    )
    dates = pd.bdate_range("2024-06-01", periods=n_days, freq="B")
    rows = [
        {
            "ticker": ticker,
            "date": d.strftime("%Y-%m-%d"),
            "open": 100 + i * 0.1,
            "high": 100 + i * 0.1 + 1,
            "low": 100 + i * 0.1 - 1,
            "close": 100 + i * 0.1 + 0.5,
            "volume": 1_000_000,
            "adj_close": 100 + i * 0.1 + 0.5,
        }
        for i, d in enumerate(dates)
    ]
    upsert_prices(pd.DataFrame(rows), db_path)


def _patch_helpers(scorecard=None, age=None, regime_ctx=None, drift_map=None):
    """screen_candidates 내부 helper 들 일괄 patch."""
    return [
        patch("nuri.trading.recommend.candidates._load_scorecard", return_value=(scorecard or {}, age)),
        patch("nuri.trading.recommend.candidates._get_regime_context", return_value=regime_ctx),
        patch("nuri.trading.recommend.candidates._get_drift_map", return_value=drift_map or {}),
    ]


# ═══════════════════════════════════════════════════════
# 218: len(df) < 50 → continue
# ═══════════════════════════════════════════════════════


class TestPriceDataInsufficient:
    def test_short_price_df_skips_ticker(self, tmp_path):
        """ticker 의 prices 가 < 50 rows → 218 continue → 후보 없음."""
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "short.db"
        init_db(p)
        _seed_minimal_ticker(p, "SHORT", n_days=30)  # 30 < 50

        with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
            with self._stack(_patch_helpers()):
                result = screen_candidates(lookback_days=5, db_path=p)

        assert result == []

    @staticmethod
    def _stack(patches):
        """contextlib.ExitStack 를 single context 로 감쌈."""
        from contextlib import ExitStack

        es = ExitStack()
        for p in patches:
            es.enter_context(p)
        return es


# ═══════════════════════════════════════════════════════
# 239: is_actionable False → continue
# ═══════════════════════════════════════════════════════


class TestSignalNotActionable:
    def test_non_actionable_signals_skipped(self, tmp_path):
        """모든 signal 이 not actionable → 239 continue 만 발생 → 후보 없음."""
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "noact.db"
        init_db(p)
        _seed_minimal_ticker(p, "TEST", n_days=100)

        with patch("nuri.core.signal_config.is_actionable", return_value=False):
            with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                with TestPriceDataInsufficient._stack(_patch_helpers()):
                    result = screen_candidates(lookback_days=5, db_path=p)

        assert result == []


# ═══════════════════════════════════════════════════════
# 263, 358-359, 368, 370, 374, 380: scorecard / drift / notes
# ═══════════════════════════════════════════════════════


class TestScreenCandidatesNotesAndScoring:
    def _force_signal_entry(self):
        """detect_signal_entries 를 patch 해 마지막 인덱스 1개 entry 반환."""
        return patch(
            "nuri.trading.recommend.candidates.detect_signal_entries",
            side_effect=lambda df, signal_id, start_idx=1: [len(df) - 1] if signal_id == "rsi_oversold" else [],
        )

    def test_low_total_trades_marks_advisory_with_low_sample_note(self, tmp_path):
        """263, 370: total_trades < MIN_TRADES_FOR_VALIDATION → ADVISORY + low-sample note."""
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "low_trades.db"
        init_db(p)
        _seed_minimal_ticker(p, "LOWTR", n_days=100)

        # total_trades=5 (< 30) — pf>1 이지만 sample 부족.
        scorecard = {
            "rsi_oversold": {
                "win_rate": 0.6,
                "profit_factor": 2.0,
                "avg_return": 1.0,
                "total_trades": 5,
            }
        }

        with self._force_signal_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                    with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                        result = screen_candidates(lookback_days=200, db_path=p)

        rsi_cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert rsi_cands
        c = rsi_cands[0]
        assert c.tier == "advisory"
        assert "low-sample" in c.notes

    def test_drift_critical_applies_multiplier_and_note(self, tmp_path):
        """358-359, 380: drift_status='critical' → multiplier 0.3 + critical note."""
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "drift.db"
        init_db(p)
        _seed_minimal_ticker(p, "DRIFT", n_days=100)

        scorecard = {
            "rsi_oversold": {
                "win_rate": 0.6,
                "profit_factor": 2.0,
                "avg_return": 1.0,
                "total_trades": 50,
            }
        }
        drift_map = {"rsi_oversold": {"status": "critical", "drift_pct": -50}}

        with self._force_signal_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                    with TestPriceDataInsufficient._stack(
                        _patch_helpers(scorecard=scorecard, age=1, drift_map=drift_map)
                    ):
                        result = screen_candidates(lookback_days=200, db_path=p)

        rsi_cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert rsi_cands
        c = rsi_cands[0]
        sd = c.scoring_detail
        assert sd is not None
        assert sd["drift_multiplier"] == 0.3
        assert "critical" in c.notes

    def test_scorecard_stale_appends_warning(self, tmp_path):
        """374: scorecard age_days > 7 → 'X일 전' note 추가."""
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "stale.db"
        init_db(p)
        _seed_minimal_ticker(p, "STALE", n_days=100)

        scorecard = {
            "rsi_oversold": {
                "win_rate": 0.6,
                "profit_factor": 2.0,
                "avg_return": 1.0,
                "total_trades": 50,
            }
        }

        with self._force_signal_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                    with TestPriceDataInsufficient._stack(
                        _patch_helpers(scorecard=scorecard, age=10)  # > 7
                    ):
                        result = screen_candidates(lookback_days=200, db_path=p)

        rsi_cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert rsi_cands
        assert "10일 전" in rsi_cands[0].notes


# ═══════════════════════════════════════════════════════
# 277-283, 368: SELL no catalyst → downgrade
# ═══════════════════════════════════════════════════════


class TestSellCatalystDowngrade:
    def test_sell_without_catalyst_downgrades_to_advisory(self, tmp_path):
        """277-283, 368: SELL ACTIONABLE + no catalyst → tier=ADVISORY, note '근거 없음'."""
        import pytest

        from nuri.quant.validation.signal_backtest import SELL_SIGNALS, SIGNAL_DEFINITIONS
        from nuri.trading.recommend.candidates import screen_candidates

        # SHADOW signal 제외 — SIGNAL_DEFINITIONS (active) ∩ SELL_SIGNALS, 정렬해서 결정적.
        active_sells = sorted(set(SELL_SIGNALS) & set(SIGNAL_DEFINITIONS.keys()))
        if not active_sells:
            pytest.skip("active SELL signal 없음")

        sell_sig = active_sells[0]

        p = tmp_path / "sell.db"
        init_db(p)
        _seed_minimal_ticker(p, "SELLT", n_days=100)

        # ACTIONABLE 조건: total_trades >= 30, pf >= 1.0
        scorecard = {
            sell_sig: {
                "win_rate": 0.55,
                "profit_factor": 1.5,
                "avg_return": 1.0,
                "total_trades": 50,
            }
        }

        # detect_signal_entries → 마지막 인덱스만 fire (sell_sig 한정)
        def _fire_sell(df, signal_id, start_idx=1):
            return [len(df) - 1] if signal_id == sell_sig else []

        # has_recent_catalyst → (False, reason) → downgrade trigger
        with patch(
            "nuri.trading.recommend.candidates.detect_signal_entries",
            side_effect=_fire_sell,
        ):
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch(
                    "nuri.core.catalyst.has_recent_catalyst",
                    return_value=(False, "최근 catalyst 없음"),
                ):
                    with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                        with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                            result = screen_candidates(lookback_days=200, db_path=p)

        sell_cands = [c for c in result if c.signal_id == sell_sig]
        assert sell_cands
        c = sell_cands[0]
        assert c.tier == "advisory"
        assert "SELL 근거 없음" in c.notes

    def test_sell_with_catalyst_keeps_actionable(self, tmp_path):
        """282-283: SELL ACTIONABLE + catalyst 있음 → tier 유지, catalyst_note 기록."""
        import pytest

        from nuri.quant.validation.signal_backtest import SELL_SIGNALS, SIGNAL_DEFINITIONS
        from nuri.trading.recommend.candidates import screen_candidates

        active_sells = sorted(set(SELL_SIGNALS) & set(SIGNAL_DEFINITIONS.keys()))
        if not active_sells:
            pytest.skip("active SELL signal 없음")

        sell_sig = active_sells[0]

        p = tmp_path / "sell_cat.db"
        init_db(p)
        _seed_minimal_ticker(p, "SELLOK", n_days=100)

        scorecard = {
            sell_sig: {
                "win_rate": 0.55,
                "profit_factor": 1.5,
                "avg_return": 1.0,
                "total_trades": 50,
            }
        }

        def _fire_sell(df, signal_id, start_idx=1):
            return [len(df) - 1] if signal_id == sell_sig else []

        with patch(
            "nuri.trading.recommend.candidates.detect_signal_entries",
            side_effect=_fire_sell,
        ):
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch(
                    "nuri.core.catalyst.has_recent_catalyst",
                    return_value=(True, "earnings_miss"),
                ):
                    with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                        with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                            result = screen_candidates(lookback_days=200, db_path=p)

        sell_cands = [c for c in result if c.signal_id == sell_sig]
        assert sell_cands
        c = sell_cands[0]
        # ACTIONABLE 유지 (catalyst 존재) + scoring_detail catalyst_note 기록
        assert c.tier == "actionable"
        sd = c.scoring_detail
        assert sd is not None
        assert sd["catalyst_note"].startswith("catalyst:")


# ═══════════════════════════════════════════════════════
# 409→408, 418→424, 427-428: conflict detection 분기
# ═══════════════════════════════════════════════════════


class TestConflictDetectionBranches:
    def _setup_actionable(self, tmp_path, name):
        """ACTIONABLE rsi_oversold 후보 생성 환경."""
        p = tmp_path / f"{name}.db"
        init_db(p)
        _seed_minimal_ticker(p, "CONF", n_days=100)
        scorecard = {
            "rsi_oversold": {
                "win_rate": 0.6,
                "profit_factor": 2.0,
                "avg_return": 1.0,
                "total_trades": 50,
            }
        }
        return p, scorecard

    def _force_entry(self):
        return patch(
            "nuri.trading.recommend.candidates.detect_signal_entries",
            side_effect=lambda df, sid, start_idx=1: [len(df) - 1] if sid == "rsi_oversold" else [],
        )

    def test_non_direction_conflict_type_not_marked(self, tmp_path):
        """409→408: cf.conflict_type != 'direction_conflict' → 후보 conflict 미설정."""
        from nuri.trading.recommend.candidates import screen_candidates

        p, scorecard = self._setup_actionable(tmp_path, "nondir")

        # detect_conflicts 가 다른 type 반환 → conflict_tickers 비어있음.
        non_dir_conflict = MagicMock(
            ticker="CONF",
            conflict_type="weight_imbalance",
            severity="medium",
        )

        with self._force_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch(
                    "nuri.trading.engine.conflicts.detect_conflicts",
                    return_value=[non_dir_conflict],
                ):
                    with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                        result = screen_candidates(lookback_days=200, db_path=p)

        cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert cands
        assert cands[0].conflict == ""  # 미설정 — 409 False 분기 통과 증거

    def test_low_severity_conflict_skips_discount(self, tmp_path):
        """418→424: sev='medium' (not 'high') → conflict 표시는 되지만 0.5 할인 X."""
        from nuri.trading.recommend.candidates import screen_candidates

        p, scorecard = self._setup_actionable(tmp_path, "lowsev")
        cf = MagicMock(
            ticker="CONF",
            conflict_type="direction_conflict",
            severity="medium",
        )

        with self._force_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch(
                    "nuri.trading.engine.conflicts.detect_conflicts",
                    return_value=[cf],
                ):
                    with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                        result = screen_candidates(lookback_days=200, db_path=p)

        cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert cands
        c = cands[0]
        assert c.conflict == "direction_conflict"
        # high 할인 없음 → notes 에 충돌 텍스트 없음.
        assert "충돌" not in c.notes
        # 418 False → 419-422 skip. conflict_penalty 는 1.0 으로 기록 (424 block 은 항상 실행).
        sd = c.scoring_detail
        assert sd is not None
        assert sd["conflict_penalty"] == 1.0

    def test_detect_conflicts_exception_is_swallowed(self, tmp_path):
        """427-428: detect_conflicts raise → except 흡수 → 후보 정상 반환."""
        from nuri.trading.recommend.candidates import screen_candidates

        p, scorecard = self._setup_actionable(tmp_path, "raise")

        with self._force_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch(
                    "nuri.trading.engine.conflicts.detect_conflicts",
                    side_effect=RuntimeError("conflict detection 실패"),
                ):
                    with TestPriceDataInsufficient._stack(_patch_helpers(scorecard=scorecard, age=1)):
                        result = screen_candidates(lookback_days=200, db_path=p)

        # 예외 흡수 → 후보 리스트 정상 반환.
        cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert cands
        assert cands[0].conflict == ""  # exception 으로 미설정


# ═══════════════════════════════════════════════════════
# 레짐 교차분석 stats 사용 vs 폴백 — scoring_detail 기록
# ═══════════════════════════════════════════════════════


class TestRegimeStatsProvenance:
    """신뢰도가 교차분석 stats 를 썼는지, 폴백했다면 왜인지 scoring_detail 에 남는다."""

    _SCORECARD = {"rsi_oversold": {"win_rate": 0.6, "profit_factor": 2.0, "avg_return": 1.0, "total_trades": 50}}

    def _run(self, tmp_path, regime_ctx) -> dict:
        from nuri.trading.recommend.candidates import screen_candidates

        p = tmp_path / "prov.db"
        init_db(p)
        _seed_minimal_ticker(p, "PROV", n_days=100)
        with TestScreenCandidatesNotesAndScoring()._force_signal_entry():
            with patch("nuri.core.signal_config.is_actionable", return_value=True):
                with patch("nuri.trading.engine.conflicts.detect_conflicts", return_value=[]):
                    with TestPriceDataInsufficient._stack(
                        _patch_helpers(scorecard=self._SCORECARD, age=1, regime_ctx=regime_ctx)
                    ):
                        result = screen_candidates(lookback_days=200, db_path=p)
        cands = [c for c in result if c.signal_id == "rsi_oversold"]
        assert cands
        sd = cands[0].scoring_detail
        assert sd is not None
        return sd

    @staticmethod
    def _ctx(regime_stats, stats_regime="sideways_high_vol", reason=""):
        return {
            "regime": "sector_rotation",
            "recommended": [],
            "avoid": [],
            "position": "normal",
            "regime_stats": regime_stats,
            "stats_regime": stats_regime,
            "stats_fallback_reason": reason,
        }

    def test_special_regime_uses_base_regime_stats(self, tmp_path):
        stats = {"rsi_oversold": {"win_rate": 0.8, "pf": 2.5, "trades": 12, "avg_return": 2.0}}
        sd = self._run(tmp_path, self._ctx(stats))
        assert sd["regime"] == "sector_rotation"
        assert sd["stats_regime"] == "sideways_high_vol"
        assert sd["confidence_source"] == "base_regime_stats"
        assert "fallback_reason" not in sd
        # 0.8×60 + min(2.5/5,1)×40 = 68
        assert sd["base_confidence"] == 68.0

    def test_base_regime_uses_own_stats(self, tmp_path):
        stats = {"rsi_oversold": {"win_rate": 0.8, "pf": 2.5, "trades": 12, "avg_return": 2.0}}
        ctx = self._ctx(stats) | {"regime": "sideways_high_vol"}
        sd = self._run(tmp_path, ctx)
        assert sd["confidence_source"] == "regime_stats"

    def test_base_regime_unavailable_records_fallback(self, tmp_path):
        sd = self._run(tmp_path, self._ctx({}, stats_regime="", reason="base_regime_unavailable"))
        assert sd["confidence_source"] == "fallback"
        assert sd["fallback_reason"] == "base_regime_unavailable"
        assert sd["stats_regime"] == ""

    def test_signal_missing_from_regime_stats_records_fallback(self, tmp_path):
        stats = {"bb_bounce": {"win_rate": 0.8, "pf": 2.5, "trades": 12, "avg_return": 2.0}}
        sd = self._run(tmp_path, self._ctx(stats))
        assert sd["confidence_source"] == "fallback"
        assert sd["fallback_reason"] == "signal_not_in_regime_stats"

    def test_empty_cross_analysis_records_fallback(self, tmp_path):
        sd = self._run(tmp_path, self._ctx({}))
        assert sd["fallback_reason"] == "no_cross_analysis_stats"

    def test_no_regime_context_records_fallback(self, tmp_path):
        sd = self._run(tmp_path, None)
        assert sd["fallback_reason"] == "no_regime_context"
        assert sd["stats_regime"] == ""


@pytest.mark.parametrize("special", ["euphoria", "stagflation", "recovery", "sector_rotation"])
def test_regime_context_carries_base_regime_stats(special):
    """_get_regime_context → map_regime_to_strategy 실경로: 특수 레짐마다 기본 레짐 stats 가 ctx 로 온다."""
    from nuri.quant.regime import strategy_map as sm
    from nuri.quant.regime.classifier import RegimeState
    from nuri.trading.recommend.candidates import _get_regime_context

    rs = RegimeState(
        date="2026-12-18",
        trend="sideways",
        volatility="high",
        regime=special,
        confidence=0.5,
        details={"base_regime": "sideways_high_vol", "special_regime": special},
    )
    cross = pd.DataFrame(
        [
            {
                "signal_id": "rsi_oversold",
                "regime": "sideways_high_vol",
                "trades": 12,
                "win_rate": 0.75,
                "avg_return": 3.1,
                "profit_factor": 2.4,
            }
        ]
    )
    macro = MagicMock(total_score=50, interpretation="Neutral")
    with (
        patch("nuri.quant.regime.classifier.classify_regime", return_value=rs),
        patch.object(sm, "analyze_signal_by_regime", return_value=cross),
        patch.object(sm, "compute_macro_score", return_value=macro),
    ):
        ctx = _get_regime_context()

    assert ctx is not None
    assert ctx["regime"] == special
    assert ctx["stats_regime"] == "sideways_high_vol"
    assert ctx["stats_fallback_reason"] == ""
    assert ctx["regime_stats"]["rsi_oversold"]["trades"] == 12


class TestRecentWindowOnly:
    """최근 구간만 판정해도 전체 기간을 판정한 뒤 걸러낸 것과 같은 후보가 나온다 (#2262)."""

    N_DAYS = 300

    @pytest.fixture()
    def seeded(self, tmp_path):
        p = tmp_path / "window.db"
        init_db(p)
        i = np.arange(self.N_DAYS)
        dates = pd.bdate_range(end="2025-06-30", periods=self.N_DAYS).strftime("%Y-%m-%d")
        base = {"account": "test", "quantity": 1, "avg_price": 100, "currency": "USD", "sector": "Tech"}
        for n, ticker in enumerate(["AAA", "BBB", "CCC"]):
            upsert_portfolio([{**base, "ticker": ticker}], p)
            close = 100 + i * 0.1 + np.sin(i / (5 + n)) * 12
            volume = np.full(self.N_DAYS, 1_000_000)
            volume[-3 - n] = 9_000_000
            frame = {"ticker": ticker, "date": dates, "open": close, "high": close + 1, "low": close - 1}
            upsert_prices(pd.DataFrame({**frame, "close": close, "volume": volume, "adj_close": close}), p)
        return p

    @staticmethod
    def _screen(db_path, lookback_days):
        # catalyst 판정은 오늘 날짜를 읽는다 — 두 실행이 자정을 넘겨도 같게 고정한다
        catalyst = patch("nuri.core.catalyst.has_recent_catalyst", return_value=(True, "synthetic"))
        # 시그널마다 다른 승률 — 신뢰도와 정렬 순서까지 비교되게 한다
        scorecard = {
            s: {"win_rate": 0.4 + 0.02 * n, "profit_factor": 1.5, "avg_return": 1.0, "total_trades": 100}
            for n, s in enumerate(signal_backtest.SIGNAL_DEFINITIONS)
        }
        with TestPriceDataInsufficient._stack([*_patch_helpers(scorecard=scorecard), catalyst]):
            return [asdict(c) for c in candidates_mod.screen_candidates(lookback_days=lookback_days, db_path=db_path)]

    @pytest.mark.parametrize("lookback_days", [0, 1, 5, 30, 299, 300, 1000])
    def test_same_candidates_as_the_full_scan(self, seeded, monkeypatch, lookback_days):
        got = self._screen(seeded, lookback_days)

        def full_scan(df, signal_id, start_idx=1):
            detector = signal_backtest.SIGNAL_DEFINITIONS[signal_id]["entry"]
            return [i for i in [i for i in range(1, len(df)) if detector(df, i)] if i >= start_idx]

        monkeypatch.setattr(candidates_mod, "detect_signal_entries", full_scan)
        assert got == self._screen(seeded, lookback_days)
        if lookback_days == 0:
            assert got == []
        if lookback_days >= 30:  # 비교가 공허하지 않다
            assert len(got) > 3
            assert len({c["confidence"] for c in got if c["confidence"] > 0}) > 1
            assert {c["direction"] for c in got} == {"BUY", "SELL"}

    def test_detectors_get_the_whole_frame_but_only_recent_rows(self, seeded, monkeypatch):
        """결과 비교는 전체 판정으로 되돌아가도 통과한다 — 판정한 행 번호를 직접 잠근다."""
        seen = []
        for defn in signal_backtest.SIGNAL_DEFINITIONS.values():
            monkeypatch.setitem(defn, "entry", lambda df, i: bool(seen.append((len(df), i))))
        self._screen(seeded, 5)
        assert set(seen) == {(self.N_DAYS, i) for i in range(self.N_DAYS - 5, self.N_DAYS)}
