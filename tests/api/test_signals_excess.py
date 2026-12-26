"""초과 승률(무작위 진입 대비) 필드 — /api/scorecard · /api/candidates 는 표시용 값만 덧붙인다."""

from dataclasses import asdict

import numpy as np
import pandas as pd
import pytest

import nuri.api.routes.signals as signals_mod
from nuri.core.db import DatabaseError, get_db, upsert_macro, upsert_portfolio, upsert_prices
from nuri.core.signal_config import list_buy_signals, list_sell_signals
from nuri.core.timezone import today_kst
from nuri.trading.engine import memory
from nuri.trading.recommend import candidates as candidates_mod

NEW_KEYS = {"excess_all_time", "excess_recent_90d", "excess_snapshot_date"}
EMPTY_ALL = {"excess_win_rate": None, "baseline_trades": None, "entry_dates": None}
EMPTY_RECENT = {**EMPTY_ALL, "small_sample": None}


def _snapshot(rows: list[tuple]) -> None:
    """(snapshot_date, signal_id, regime, period, excess, baseline_trades, entry_dates)"""
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, "
            "profit_factor, avg_return, excess_win_rate, baseline_trades, entry_dates) "
            "VALUES (?, ?, ?, ?, 100, 0.5, 1.2, 0.4, ?, ?, ?)",
            rows,
        )


def _count_queries(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []
    real = signals_mod.query
    monkeypatch.setattr(signals_mod, "query", lambda *a, **k: calls.append(a) or real(*a, **k))
    return calls


@pytest.fixture()
def reports(tmp_path, monkeypatch):
    """data/reports 를 tmp 로 돌린다 — 라우트는 자기 파일 위치에서, 후보 스크리너는 REPORT_DIR 에서 찾는다."""
    root = tmp_path / "repo"
    monkeypatch.setattr(signals_mod, "__file__", str(root / "nuri" / "api" / "routes" / "signals.py"))
    report_dir = root / "data" / "reports"
    monkeypatch.setattr(candidates_mod, "REPORT_DIR", report_dir)

    def write(day: str, signal_ids: list[str]) -> None:
        (report_dir / day).mkdir(parents=True)
        pd.DataFrame(
            [
                {"signal_id": s, "ticker": None, "total_trades": 100, "win_rate": 0.55, "profit_factor": 1.6,
                 "avg_return": 1.1, "return_basis": "signal_direction"}
                for s in signal_ids
            ]
        ).to_csv(report_dir / day / "signal_scorecard.csv", index=False)  # fmt: skip

    return write


class TestScorecardExcess:
    def test_values_join_when_the_dates_match(self, client, reports):
        reports("2026-05-04", ["rsi_oversold", "gap_up", "sma_golden", "macd_golden"])
        _snapshot(
            [
                ("2026-05-04", "rsi_oversold", None, "all_time", 0.031, 812, 240),
                ("2026-05-04", "rsi_oversold", None, "recent_90d", -0.02, 64, 31),
                # 최근 행이 없는 시그널도 전체 값은 나온다 (detect_drift 는 이 시그널을 버린다)
                ("2026-05-04", "gap_up", None, "all_time", 0.01, 90, 40),
                # 기준선을 계산했지만 비교 가능한 거래가 없다
                ("2026-05-04", "sma_golden", None, "recent_90d", None, 0, 0),
            ]
        )
        data = client.get("/api/scorecard").json()
        rows = {r["signal_id"]: r for r in data["scorecard"]}

        assert data["date"] == "2026-05-04"
        assert {r["excess_snapshot_date"] for r in rows.values()} == {"2026-05-04"}
        rsi = rows["rsi_oversold"]
        assert rsi["excess_all_time"] == {"excess_win_rate": 0.031, "baseline_trades": 812, "entry_dates": 240}
        assert rsi["excess_recent_90d"] == {
            "excess_win_rate": -0.02,
            "baseline_trades": 64,
            "entry_dates": 31,
            "small_sample": False,
        }
        assert rows["gap_up"]["excess_all_time"]["excess_win_rate"] == 0.01
        assert rows["gap_up"]["excess_recent_90d"] == EMPTY_RECENT
        assert rows["sma_golden"]["excess_recent_90d"] == {
            "excess_win_rate": None,
            "baseline_trades": 0,
            "entry_dates": 0,
            "small_sample": True,
        }
        assert rows["macd_golden"]["excess_all_time"] == EMPTY_ALL

    def test_existing_fields_and_order_are_unchanged(self, client, reports):
        ids = ["sma_golden", "gap_up", "rsi_oversold"]
        reports("2026-05-04", ids)
        _snapshot([("2026-05-04", "gap_up", None, "all_time", 0.9, 500, 100)])
        rows = client.get("/api/scorecard").json()["scorecard"]
        assert [{k: v for k, v in r.items() if k not in NEW_KEYS} for r in rows] == [
            {"signal_id": s, "total_trades": 100, "win_rate": 0.55, "profit_factor": 1.6, "avg_return": 1.1,
             "return_basis": "signal_direction"}
            for s in ids
        ]  # fmt: skip

    @pytest.mark.parametrize("snapshot_date", ["2026-05-03", "2026-05-05"])
    def test_a_snapshot_from_another_day_is_not_joined(self, client, reports, snapshot_date):
        reports("2026-05-04", ["rsi_oversold"])
        _snapshot([(snapshot_date, "rsi_oversold", None, "all_time", 0.031, 812, 240)])
        row = client.get("/api/scorecard").json()["scorecard"][0]
        assert {k: row[k] for k in NEW_KEYS} == {
            "excess_all_time": EMPTY_ALL,
            "excess_recent_90d": EMPTY_RECENT,
            "excess_snapshot_date": None,
        }

    def test_a_snapshot_without_baseline_columns_is_null(self, client, reports):
        """migration 81 전 스냅샷 — 열이 NULL 이면 값도 표본 판정도 null 이다."""
        reports("2026-05-04", ["rsi_oversold"])
        _snapshot([("2026-05-04", "rsi_oversold", None, p, None, None, None) for p in ("all_time", "recent_90d")])
        row = client.get("/api/scorecard").json()["scorecard"][0]
        assert row["excess_all_time"] == EMPTY_ALL
        assert row["excess_recent_90d"] == EMPTY_RECENT
        assert row["excess_snapshot_date"] == "2026-05-04"

    @pytest.mark.parametrize("unknown", [(0.05, None, None), (0.05, 100, None), (0.05, None, 40)])
    def test_a_rerun_without_a_baseline_replaces_the_earlier_value(self, client, reports, unknown):
        """표본 크기를 모르는 값은 내보내지 않고, 같은 날 앞선 실행의 값으로 되돌아가지도 않는다."""
        reports("2026-05-04", ["rsi_oversold"])
        for values in [(0.03, 800, 240), unknown]:
            _snapshot([("2026-05-04", "rsi_oversold", None, p, *values) for p in ("all_time", "recent_90d")])
        row = client.get("/api/scorecard").json()["scorecard"][0]
        assert row["excess_all_time"] == EMPTY_ALL
        assert row["excess_recent_90d"] == EMPTY_RECENT

    def test_a_newer_snapshot_hides_the_one_from_the_scorecard_day(self, client, reports):
        reports("2026-05-04", ["rsi_oversold"])
        _snapshot([(d, "rsi_oversold", None, "all_time", 0.03, 800, 240) for d in ("2026-05-04", "2026-05-11")])
        row = client.get("/api/scorecard").json()["scorecard"][0]
        assert row["excess_all_time"] == EMPTY_ALL
        assert row["excess_snapshot_date"] is None

    def test_one_query_for_all_rows(self, client, reports, monkeypatch):
        reports("2026-05-04", ["rsi_oversold", "gap_up", "sma_golden"])
        calls = _count_queries(monkeypatch)
        assert len(client.get("/api/scorecard").json()["scorecard"]) == 3
        assert len(calls) == 1

    def test_the_last_rerun_of_the_day_wins_and_other_rows_are_ignored(self, client, reports):
        reports("2026-05-04", ["rsi_oversold"])
        _snapshot(
            [
                ("2026-04-27", "rsi_oversold", None, "all_time", 0.99, 1, 1),
                ("2026-05-04", "rsi_oversold", None, "all_time", 0.01, 700, 200),
                ("2026-05-04", "rsi_oversold", None, "all_time", 0.03, 800, 240),
                ("2026-05-04", "rsi_oversold", "bull", "all_time", 0.88, 2, 2),
                ("2026-05-04", "rsi_oversold", None, "recent_30d", 0.77, 3, 3),
                # 더 새로운 날짜의 레짐 행은 "최신 스냅샷" 을 바꾸지 않는다
                ("2026-05-11", "agent_x_accuracy", "all", "all_time", None, None, None),
            ]
        )
        row = client.get("/api/scorecard").json()["scorecard"][0]
        assert row["excess_all_time"] == {"excess_win_rate": 0.03, "baseline_trades": 800, "entry_dates": 240}
        assert row["excess_recent_90d"] == EMPTY_RECENT

    @pytest.mark.parametrize(
        "trades,days,small", [(30, 15, False), (29, 15, True), (30, 14, True), (29, 14, True)]
    )  # fmt: skip
    def test_small_sample_uses_the_memory_floor(self, client, reports, monkeypatch, trades, days, small):
        monkeypatch.setattr(memory, "DRIFT_MIN_RECENT_TRADES", 30)
        monkeypatch.setattr(memory, "DRIFT_MIN_RECENT_ENTRY_DATES", 15)
        reports("2026-05-04", ["rsi_oversold"])
        _snapshot([("2026-05-04", "rsi_oversold", None, "recent_90d", 0.05, trades, days)])
        assert client.get("/api/scorecard").json()["scorecard"][0]["excess_recent_90d"]["small_sample"] is small

        # 하한은 memory.py 의 상수를 따라간다 — 여기에 복사된 숫자가 아니다
        monkeypatch.setattr(memory, "DRIFT_MIN_RECENT_TRADES", 1)
        monkeypatch.setattr(memory, "DRIFT_MIN_RECENT_ENTRY_DATES", 1)
        assert client.get("/api/scorecard").json()["scorecard"][0]["excess_recent_90d"]["small_sample"] is False


def _fail(*_args, **_kwargs):
    raise DatabaseError("strategy_memory unreadable")


class TestCandidatesUnchanged:
    """후보의 기존 필드·신뢰도·순서는 새 필드가 있든 없든 같다."""

    @pytest.fixture()
    def screened(self, client, reports):
        tickers = ["AAA", "BBB", "CCC"]
        upsert_portfolio(
            [
                {"account": "test", "ticker": t, "quantity": 1, "avg_price": 100, "currency": "USD", "sector": "Tech"}
                for t in tickers
            ]
        )
        dates = pd.bdate_range(end=today_kst(), periods=300)
        frames = []
        for n, ticker in enumerate(["SPY", *tickers]):
            i = np.arange(300)
            close = 100 + i * 0.1 + np.sin(i / (5 + n)) * 12
            volume = np.full(300, 1_000_000)
            volume[-3 - n] = 9_000_000
            frames.append(
                pd.DataFrame(
                    {"ticker": ticker, "date": dates.strftime("%Y-%m-%d"), "open": close, "high": close + 1,
                     "low": close - 1, "close": close, "volume": volume, "adj_close": close}
                )
            )  # fmt: skip
        upsert_prices(pd.concat(frames, ignore_index=True))
        upsert_macro([{"indicator": "vix", "date": today_kst(), "value": 15.0, "source": "test"}])
        ids = [*list_buy_signals(), *list_sell_signals()]
        reports(today_kst(), ids)
        rows = []
        for n, s in enumerate(ids):
            # 시그널마다 다른 drift 등급이 나오게 해 신뢰도가 갈리게 한다
            rows.append((today_kst(), s, None, "all_time", 0.02, 800 + n, 200))
            rows.append((today_kst(), s, None, "recent_90d", 0.02 - 0.1 * (n % 3), 60, 30))
        _snapshot(rows)
        return client

    def test_only_new_keys_are_added(self, screened, monkeypatch):
        before = [asdict(c) for c in candidates_mod.screen_candidates(lookback_days=30)]
        with_values = screened.get("/api/candidates?days=30").json()
        with monkeypatch.context() as m:
            m.setattr(signals_mod, "query", _fail)
            without_values = screened.get("/api/candidates?days=30").json()

        def existing(payload):
            return [{k: v for k, v in c.items() if k not in NEW_KEYS} for c in payload["candidates"]]

        # 비교가 공허하지 않다: 후보가 여럿이고, 신뢰도가 갈리고, 한쪽에만 값이 있다
        assert len(before) > 3
        assert len({c["confidence"] for c in before if c["confidence"] > 0}) > 1
        trades = {s: 800 + n for n, s in enumerate([*list_buy_signals(), *list_sell_signals()])}
        assert len({c["signal_id"] for c in with_values["candidates"]}) > 1
        for c in with_values["candidates"]:
            assert c["excess_all_time"]["baseline_trades"] == trades[c["signal_id"]]  # 자기 시그널의 값
            assert c["excess_recent_90d"]["small_sample"] is False
            assert c["excess_snapshot_date"] == today_kst()
        assert all(c["excess_all_time"] == EMPTY_ALL for c in without_values["candidates"])

        assert existing(with_values) == before
        assert existing(without_values) == before
        assert not NEW_KEYS & set(before[0]["scoring_detail"])
        actionable = [c for c in before if c["tier"] == "actionable" and c["regime_fit"]]
        for payload in (with_values, without_values):
            assert payload["count"] == len(before)
            assert payload["buy"] == sum(c["direction"] == "BUY" for c in actionable)
            assert payload["sell"] == sum(c["direction"] == "SELL" for c in actionable)

    def test_one_query_for_all_candidates(self, screened, monkeypatch):
        calls = _count_queries(monkeypatch)
        assert screened.get("/api/candidates?days=30").json()["count"] > 1
        assert len(calls) == 1


def test_scorecard_survives_a_failed_read(client, reports, monkeypatch):
    reports("2026-05-04", ["rsi_oversold"])
    monkeypatch.setattr(signals_mod, "query", _fail)
    r = client.get("/api/scorecard")
    assert r.status_code == 200
    row = r.json()["scorecard"][0]
    assert row["win_rate"] == 0.55
    assert row["excess_all_time"] == EMPTY_ALL
    assert row["excess_snapshot_date"] is None


def test_rerun_without_recent_trades_clears_previous_period(client, reports):
    reports("2026-05-04", ["gap_up"])
    _snapshot(
        [
            ("2026-05-04", "gap_up", None, "all_time", 0.01, 100, 50),
            ("2026-05-04", "gap_up", None, "recent_90d", -0.2, 40, 20),
            ("2026-05-04", "gap_up", None, "all_time", 0.02, 60, 30),
        ]
    )
    row = client.get("/api/scorecard").json()["scorecard"][0]
    assert row["excess_all_time"]["baseline_trades"] == 60
    assert row["excess_recent_90d"] == EMPTY_RECENT
    assert memory.detect_drift() == []


def test_empty_candidates_keep_zero_counts(client, monkeypatch):
    monkeypatch.setattr(candidates_mod, "get_tickers", lambda **kw: [])
    monkeypatch.setattr(candidates_mod, "_get_regime_context", lambda *a: None)
    assert client.get("/api/candidates").json() == {"candidates": [], "count": 0, "buy": 0, "sell": 0}


def test_recent_only_day_cannot_hide_last_complete_day(client, reports):
    reports("2026-05-04", ["gap_up"])
    _snapshot(
        [
            ("2026-05-04", "gap_up", None, "all_time", 0.0, 100, 50),
            ("2026-05-04", "gap_up", None, "recent_90d", -0.2, 40, 20),
            ("2026-05-05", "gap_up", None, "recent_90d", 0.1, 40, 20),
        ]
    )
    assert [d.status for d in memory.detect_drift()] == ["critical"]
    assert candidates_mod._get_drift_map()["gap_up"]["status"] == "critical"
    assert client.get("/api/scorecard").json()["scorecard"][0]["excess_recent_90d"]["excess_win_rate"] == -0.2
    _snapshot([("2026-05-06", "gap_up", None, "all_time", 0.1, 60, 30)])
    assert not memory.detect_drift()
    assert signals_mod._load_excess_snapshot()[1]["gap_up"].keys() == {"all_time"}
