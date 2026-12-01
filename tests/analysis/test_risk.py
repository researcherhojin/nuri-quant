"""Tests for nuri.analysis.risk — split from tests/test_analysis_all.py (#157)."""

import pandas as pd

from nuri.core.db import query


def test_invalid_quote_is_not_reported_as_a_total_loss(db_path):
    from nuri.analysis.risk import analyze_risk
    from nuri.core.db import get_db

    with get_db(db_path) as conn:
        conn.execute("INSERT INTO portfolio(account,ticker,quantity,avg_price) VALUES ('Alpha','SYN',1,100)")
        conn.execute("INSERT INTO prices(ticker,date,close) VALUES ('SYN','2025-01-02',0)")
    risk = analyze_risk(db_path=db_path)
    assert risk["status"] == "NOT_MEASURABLE"
    assert risk["portfolio_stop_triggered"] is None
    assert risk["stop_loss_alerts"] == []


class TestRiskAnalysis:
    """From test_analysis.py."""

    def test_risk_metrics_keys(self, populated_db):
        from nuri.analysis.risk import analyze_risk

        metrics = analyze_risk()
        assert "sharpe_ratio" in metrics
        assert "cvar_95_daily_pct" in metrics


class TestRiskAnalysis_Extra:
    """From test_coverage_extra.py."""

    def test_analyze_empty(self, db_path):
        from nuri.analysis.risk import analyze_risk

        result = analyze_risk()
        assert isinstance(result, dict)


class TestRiskExtended:
    """From test_coverage_push.py."""

    def test_with_data(self, price_db):
        from nuri.analysis.risk import analyze_risk

        result = analyze_risk()
        assert isinstance(result, dict)


class TestRiskAnalysis_R9:
    """From test_coverage_round9.py."""

    def test_analyze_risk(self, rich_db):
        from nuri.analysis.risk import analyze_risk

        result = analyze_risk()
        assert isinstance(result, dict)


class TestPrintRisk:
    """From test_coverage_round22.py."""

    def test_print_empty(self, capsys):
        from nuri.analysis.risk import print_risk

        print_risk({})
        assert "데이터가 없습니다" in capsys.readouterr().out

    def test_print_normal_metrics(self, capsys):
        from nuri.analysis.risk import print_risk

        metrics = {
            "annual_return_pct": 12.5,
            "annual_volatility_pct": 18.3,
            "var_95_daily_pct": -1.8,
            "var_99_daily_pct": -2.5,
            "cvar_95_daily_pct": -2.2,
            "sharpe_ratio": 0.68,
            "sortino_ratio": 1.1,
            "max_drawdown_pct": -8.5,
            "current_drawdown_pct": -3.2,
            "beta": 1.05,
            "portfolio_stop_triggered": False,
            "stop_loss_alerts": [],
        }
        print_risk(metrics)
        out = capsys.readouterr().out
        assert "리스크 지표" in out
        assert "Sharpe" in out

    def test_print_with_stop_triggered(self, capsys):
        from nuri.analysis.risk import print_risk

        metrics = {
            "annual_return_pct": -5.0,
            "annual_volatility_pct": 30.0,
            "var_95_daily_pct": -3.5,
            "var_99_daily_pct": -4.8,
            "cvar_95_daily_pct": -4.0,
            "sharpe_ratio": -0.5,
            "sortino_ratio": -0.7,
            "max_drawdown_pct": -12.5,
            "current_drawdown_pct": -10.0,
            "beta": 1.2,
            "portfolio_stop_triggered": True,
            "stop_loss_alerts": [{"ticker": "TSLA", "pnl_pct": -25.0}],
        }
        print_risk(metrics)
        out = capsys.readouterr().out
        assert "스톱 발동" in out
        assert "손절선 도달" in out
        assert "TSLA" in out


class TestAnalyzeRiskEmpty:
    """From test_coverage_round22.py."""

    def test_empty_portfolio(self, db_path, monkeypatch):
        import nuri.analysis.risk as mod

        monkeypatch.setattr(mod, "query", lambda sql, *a, **kw: query(sql, *a, db_path=db_path, **kw))
        monkeypatch.setattr(mod, "query_df", lambda sql, *a, **kw: pd.DataFrame())
        result = mod.analyze_risk()
        assert result == {}


class TestAnalyzeRiskMocked:
    """From test_coverage_round22.py."""

    def test_empty_weights(self, db_path, monkeypatch):
        import nuri.analysis.risk as mod

        holdings_df = pd.DataFrame({"ticker": ["AAPL"], "total_qty": [10]})
        monkeypatch.setattr(mod, "query_df", lambda sql, *a, **kw: holdings_df)
        monkeypatch.setattr(mod, "query", lambda sql, *a, **kw: [])
        result = mod.analyze_risk()
        assert result["status"] == "NOT_MEASURABLE"
        assert result["stop_loss_alerts"] == []

    def test_stop_loss_alerts_sorted_worst_first(self, monkeypatch):
        """#2131: stop_loss_alerts 는 손실이 큰 순(오름차순)으로 정렬된다."""
        import nuri.analysis.risk as mod

        returns = pd.DataFrame(
            {"TST_A": [0.01, -0.02, 0.01], "TST_B": [-0.01, 0.02, -0.01], "TST_C": [-0.02, -0.01, 0.01]}
        )
        monkeypatch.setattr(
            mod, "_get_portfolio_returns", lambda db_path=None: (returns, {"TST_A": 0.4, "TST_B": 0.3, "TST_C": 0.3})
        )
        holdings_df = pd.DataFrame({"ticker": ["TST_A", "TST_B", "TST_C"], "avg_price": [100.0, 100.0, 100.0]})
        closes = {"TST_A": 80.0, "TST_B": 55.0, "TST_C": 70.0}
        monkeypatch.setattr(mod, "query_df", lambda sql, *a, **kw: holdings_df)

        def fake_query(sql, params=(), db_path=None):
            if "fed_funds_rate" in sql:
                return [{"value": 4.5}]
            return [{"close": closes[params[0]]}]

        monkeypatch.setattr(mod, "query", fake_query)
        result = mod.analyze_risk()
        assert [a["ticker"] for a in result["stop_loss_alerts"]] == ["TST_B", "TST_C", "TST_A"]
        assert [a["pnl_pct"] for a in result["stop_loss_alerts"]] == [-45.0, -30.0, -20.0]

    def test_krw_ticker_converted_to_usd_in_weights(self, monkeypatch):
        """KRW(.KS/.KQ) 종목은 USD 환산 후 비중을 계산해 원화 종가 과대 반영을 막는다."""
        import nuri.analysis.risk as mod

        holdings_df = pd.DataFrame({"ticker": ["TST_US", "000001.KS"], "total_qty": [1.0, 1.0]})
        prices_df = pd.DataFrame(
            {
                "ticker": ["TST_US", "TST_US", "000001.KS", "000001.KS"],
                "date": ["2026-01-01", "2026-01-02", "2026-01-01", "2026-01-02"],
                "close": [100.0, 101.0, 140000.0, 141400.0],
            }
        )

        def fake_query_df(sql, params=(), db_path=None):
            return holdings_df if "FROM portfolio" in sql else prices_df

        closes = {"TST_US": 100.0, "000001.KS": 140000.0}
        monkeypatch.setattr(mod, "query_df", fake_query_df)
        monkeypatch.setattr(mod, "query", lambda sql, params=(), db_path=None: [{"close": closes[params[0]]}])
        monkeypatch.setattr(mod, "latest_usd_krw_value", lambda db_path=None: 1400.0)

        _, weights = mod._get_portfolio_returns()
        # 140,000 KRW / 1,400 = $100 → TST_US($100)와 정확히 50:50 비중
        assert abs(weights["TST_US"] - 0.5) < 1e-6
        assert abs(weights["000001.KS"] - 0.5) < 1e-6

    def test_stop_loss_alerts_respect_account_strategy_limit(self, monkeypatch, capsys):
        """계좌별 손절 한도(get_stop_loss_for_account)를 적용한다."""
        import nuri.analysis.risk as mod

        returns = pd.DataFrame({"TST_A": [0.01, -0.02, 0.01], "TST_B": [-0.01, 0.02, -0.01]})
        monkeypatch.setattr(mod, "_get_portfolio_returns", lambda db_path=None: (returns, {"TST_A": 0.5, "TST_B": 0.5}))
        holdings_df = pd.DataFrame(
            {
                "ticker": ["TST_A", "TST_B"],
                "avg_price": [100.0, 100.0],
                "account": ["acct_strict", "acct_wide"],
            }
        )
        closes = {"TST_A": 88.0, "TST_B": 88.0}  # 둘 다 -12%
        monkeypatch.setattr(mod, "query_df", lambda sql, *a, **kw: holdings_df)
        monkeypatch.setattr(
            mod,
            "query",
            lambda sql, params=(), db_path=None: (
                [{"value": 4.5}] if "fed_funds_rate" in sql else [{"close": closes[params[0]]}]
            ),
        )
        monkeypatch.setattr(
            mod,
            "get_stop_loss_for_account",
            lambda acct: -10 if acct == "acct_strict" else -20,
        )

        result = mod.analyze_risk()
        assert result["stop_loss_alerts"] == [{"ticker": "TST_A", "pnl_pct": -12.0, "stop_limit_pct": -10}]
        mod.print_risk(result)
        assert "TST_A: -12.0% (한도 -10%)" in capsys.readouterr().out


def test_initial_wealth_counts_for_portfolio_stop(db_path):
    from nuri.analysis.risk import analyze_risk
    from nuri.core.db import get_db

    with get_db(db_path) as conn:
        conn.execute("INSERT INTO portfolio(account,ticker,quantity,avg_price) VALUES('Alpha','SYN',1,100)")
        conn.executemany(
            "INSERT INTO prices(ticker,date,close) VALUES('SYN',?,?)",
            [
                ("2025-01-02", 100),
                ("2025-01-03", 70),
                ("2025-01-06", 70),
                ("2025-01-07", 70),
            ],
        )
    result = analyze_risk(db_path=db_path)
    assert result["max_drawdown_pct"] == result["current_drawdown_pct"] == -30
    assert result["portfolio_stop_triggered"]
    assert result["sortino_ratio"] is None
    from starlette.responses import JSONResponse

    assert JSONResponse(result).status_code == 200
