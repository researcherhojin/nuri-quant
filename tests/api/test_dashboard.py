"""Tests for dashboard — split from test_api_all.py."""

import asyncio
import json
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from nuri.core.db import get_db, init_db, upsert_macro, upsert_portfolio, upsert_prices
from tests.api._helpers import _csv_file  # noqa: F401


class TestDashboard:
    def test_dashboard(self, client):
        r = client.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()
        assert "verdict" in data
        assert "regime" in data
        assert "actions" in data

    def test_dashboard_cached(self, client):
        """두 번 호출 — 캐시 사용."""
        r1 = client.get("/api/dashboard")
        r2 = client.get("/api/dashboard")
        assert r1.status_code == 200
        assert r2.status_code == 200


class TestDashboardAPI:
    def test_build_dashboard_empty(self, db_path):
        """빈 DB에서도 dashboard 생성 가능."""
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()
        assert isinstance(result, dict)
        assert "regime" in result
        assert "actions" in result

    def test_dashboard_exposes_account_labels(self, db_path):
        """account_labels 필드가 응답에 포함되어야 함 (#199 multi-account fix).

        frontend가 holding의 raw account → 익명 label을 lookup하기 위해 필요.
        ticker_accounts(ticker→label, 단일 매핑)는 다계좌 ticker collision을
        해결하지 못하므로 별도 필드 필요.
        """
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()
        assert "account_labels" in result
        assert isinstance(result["account_labels"], dict)

    def test_dashboard_exposes_actual_allocation_and_cash(self, db_path):
        """#213: dashboard 응답이 actual_allocation + cash_summary + target_allocation을 노출.

        #1284: 환율 행을 **직접 시드**한다. `_get_cash_balances` 는 DB 가 아니라 실제
        `config/portfolio.yaml` 을 읽는데, 그 파일은 gitignored 라 로컬에는 원화 현금이
        있고 CI 에는 파일 자체가 없다. 환율이 없으면 원화 현금이 있는 쪽만 합계가 미상이
        되므로, 시드하지 않으면 **로컬 red / CI green** 으로 갈린다.
        """
        from nuri.api.routes.dashboard import _build_dashboard

        upsert_macro([{"indicator": "usd_krw", "date": "2026-08-29", "value": 1380.0, "source": "test"}])

        result = _build_dashboard()
        assert result["fx_unavailable"] is None, "환율을 시드했는데 환산 불가로 판정했다"
        assert "actual_allocation" in result
        assert "target_allocation" in result
        assert "cash_summary" in result
        actual = result["actual_allocation"]
        assert set(actual.keys()) == {"long", "short", "cash"}
        assert actual["long"] + actual["short"] + actual["cash"] == 100
        cs = result["cash_summary"]
        assert "accounts" in cs and isinstance(cs["accounts"], list)
        assert "total_cash_usd" in cs and isinstance(cs["total_cash_usd"], (int, float))


class TestCashBalances:
    """#213: _get_cash_balances() — portfolio.yaml에서 cash 파싱."""

    def test_compute_actual_allocation_holdings_only(self):
        from nuri.api.routes.dashboard import _compute_actual_allocation

        result = _compute_actual_allocation([{"value": 10000}], 0)
        assert result == {"long": 100, "short": 0, "cash": 0}

    def test_compute_actual_allocation_cash_only(self):
        from nuri.api.routes.dashboard import _compute_actual_allocation

        result = _compute_actual_allocation([], 5000)
        assert result == {"long": 0, "short": 0, "cash": 100}

    def test_compute_actual_allocation_empty_portfolio(self):
        from nuri.api.routes.dashboard import _compute_actual_allocation

        result = _compute_actual_allocation([], 0)
        assert result == {"long": 0, "short": 0, "cash": 100}

    def test_compute_actual_allocation_mixed(self):
        from nuri.api.routes.dashboard import _compute_actual_allocation

        # holdings 46, cash 54 → 46% / 54%
        result = _compute_actual_allocation([{"value": 4600}], 5400)
        assert result is not None
        assert result["long"] == 46
        assert result["cash"] == 54
        assert result["short"] == 0

    def test_compute_actual_allocation_rounds_to_100(self):
        """반올림 오차 흡수로 long + cash = 100 보장."""
        from nuri.api.routes.dashboard import _compute_actual_allocation

        # 333/1000 = 33.3%, 667/1000 = 66.7% → round(33.3)=33, cash=67
        result = _compute_actual_allocation([{"value": 333}], 667)
        assert result is not None
        assert result["long"] + result["cash"] == 100

    def test_get_cash_balances_missing_yaml(self, tmp_path, monkeypatch):
        """portfolio.yaml 없으면 빈 cash 반환 (graceful)."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(
            dash_mod,
            "__file__",
            str(tmp_path / "fake_dashboard.py"),
        )
        # tmp_path에 portfolio.yaml 없음 → FileNotFoundError → 빈 dict 반환
        result = dash_mod._get_cash_balances(exchange_rate=1400)
        assert result == {"accounts": [], "total_cash_usd": 0.0}

    def test_get_cash_balances_parses_usd_and_krw(self, tmp_path, monkeypatch):
        """cash_usd + cash_krw 파싱 → USD 환산."""
        import nuri.api.routes.dashboard as dash_mod

        # 임시 portfolio.yaml 생성
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        portfolio_yaml = config_dir / "portfolio.yaml"
        portfolio_yaml.write_text(
            "accounts:\n"
            "  acct_a:\n"
            "    name: Test A\n"
            "    strategy: core\n"
            "    cash_usd: 1000.0\n"
            "    cash_krw: 1400000\n"
            "  acct_b:\n"
            "    name: Test B\n"
            "    strategy: active\n"
            "    cash_usd: 500.0\n",
            encoding="utf-8",
        )
        # __file__을 tmp_path 하위로 패치 → config/portfolio.yaml resolve 위치 변경
        # dashboard.py의 경로 계산: Path(__file__).parent.parent.parent.parent / "config" / "portfolio.yaml"
        # 즉 __file__이 tmp_path/level1/level2/level3/level4.py 이면 tmp_path/config/portfolio.yaml로 resolve
        fake_file = tmp_path / "l1" / "l2" / "l3" / "dashboard.py"
        fake_file.parent.mkdir(parents=True)
        fake_file.touch()
        monkeypatch.setattr(dash_mod, "__file__", str(fake_file))

        result = dash_mod._get_cash_balances(exchange_rate=1400)
        # acct_a: 1000 + 1400000/1400 = 2000 USD
        # acct_b: 500 USD
        # total: 2500
        assert result["total_cash_usd"] == 2500.0
        assert len(result["accounts"]) == 2

    def test_cash_account_id_is_a_string_for_numeric_yaml_keys(self, tmp_path, monkeypatch):
        """YAML 의 숫자 계좌 키도 문자열 ID 로 낸다 — DB 의 account 와 화면 스키마가 문자열이다."""
        import nuri.api.routes.dashboard as dash_mod

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "portfolio.yaml").write_text("accounts:\n  1:\n    cash_usd: 500.0\n", encoding="utf-8")
        monkeypatch.setattr(dash_mod, "__file__", str(tmp_path / "l1" / "l2" / "l3" / "dashboard.py"))

        assert dash_mod._get_cash_balances(exchange_rate=1400)["accounts"][0]["account_id"] == "1"

    def test_get_cash_balances_skips_non_dict_entries(self, tmp_path, monkeypatch):
        """malformed yaml — accounts 아래에 dict가 아닌 값이 있으면 건너뜀 (방어적 guard).

        covers dashboard.py line 335 (`if not isinstance(info, dict): continue`).
        실전에서 portfolio.yaml이 `accounts: null` 이거나 잘못된 YAML을 먹었을 때 crash 방지.
        """
        import nuri.api.routes.dashboard as dash_mod

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        portfolio_yaml = config_dir / "portfolio.yaml"
        # 하나는 dict, 하나는 null, 하나는 string — 모두 yaml 파싱 가능하지만 non-dict
        portfolio_yaml.write_text(
            "accounts:\n"
            "  good:\n"
            "    strategy: core\n"
            "    cash_usd: 500.0\n"
            "  broken_null: null\n"
            "  broken_str: unexpected string\n",
            encoding="utf-8",
        )
        fake_file = tmp_path / "l1" / "l2" / "l3" / "dashboard.py"
        fake_file.parent.mkdir(parents=True)
        fake_file.touch()
        monkeypatch.setattr(dash_mod, "__file__", str(fake_file))

        # 예외 없이 good 계정만 집계되어야 함
        result = dash_mod._get_cash_balances(exchange_rate=1400)
        assert result["total_cash_usd"] == 500.0
        assert len(result["accounts"]) == 1

    def test_krw_cash_without_a_rate_is_unknown_not_zero(self, tmp_path, monkeypatch):
        """#1284: 원화 현금이 있는데 환율이 없으면 그 계좌 합계도 총합도 미상이다.

        미상 계좌는 금액 없이 **목록에 남는다**(빈 줄이 0원보다 정직하다). 총합을 아는 계좌만 더해 내면
        조용히 과소집계된다.
        """
        import nuri.api.routes.dashboard as dash_mod

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "portfolio.yaml").write_text(
            "accounts:\n"
            "  acct_krw:\n"
            "    label: Brokerage Alpha\n"
            "    cash_krw: 140000\n"
            "  acct_usd:\n"
            "    label: Brokerage Beta\n"
            "    cash_usd: 500.0\n",
            encoding="utf-8",
        )
        fake_file = tmp_path / "l1" / "l2" / "l3" / "dashboard.py"
        fake_file.parent.mkdir(parents=True)
        fake_file.touch()
        monkeypatch.setattr(dash_mod, "__file__", str(fake_file))

        assert dash_mod._get_cash_balances(exchange_rate=None) == {
            "accounts": [
                {
                    "account_id": "acct_krw",
                    "account": "Brokerage Alpha",
                    "cash_usd": 0.0,
                    "cash_krw": 140000.0,
                    "total_usd": None,
                },
                {
                    "account_id": "acct_usd",
                    "account": "Brokerage Beta",
                    "cash_usd": 500.0,
                    "cash_krw": 0.0,
                    "total_usd": 500.0,
                },
            ],
            "total_cash_usd": None,
        }

    def test_cache_mechanism(self, db_path, monkeypatch):
        """캐시 동작 확인."""
        import nuri.api.routes.dashboard as dash_mod

        dash_mod._cache["data"] = None
        dash_mod._cache["timestamp"] = 0

        result1 = dash_mod.get_dashboard()
        assert isinstance(result1, dict)

        # 두 번째 호출은 캐시 사용
        dash_mod._cache["timestamp"] = _time.time()
        result2 = dash_mod.get_dashboard()
        assert result2 == result1


class TestDashboardBuildExtended:
    @pytest.fixture()
    def rich_db(self, db_path):
        from nuri.core.timezone import today_kst

        today = today_kst()

        with get_db(db_path) as conn:
            for t, q, p, s in [
                ("AAPL", 10, 150, "Technology"),
                ("MSFT", 5, 300, "Software"),
                ("TSLA", 8, 340, "SectorA"),
                ("SPY", 50, 450, "Index"),
            ]:
                conn.execute(
                    "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("test", t, q, p, "USD", s),
                )

        dates = pd.date_range(end=today, periods=300)
        for ticker, base in [("SPY", 400), ("AAPL", 140), ("MSFT", 280), ("TSLA", 300)]:
            close = np.linspace(base, base * 1.2, 300) + np.random.normal(0, 1, 300)
            df = pd.DataFrame(
                {
                    "ticker": ticker,
                    "date": [d.strftime("%Y-%m-%d") for d in dates],
                    "open": close * 0.99,
                    "high": close * 1.01,
                    "low": close * 0.98,
                    "close": close,
                    "volume": [1000000] * 300,
                    "adj_close": close,
                }
            )
            upsert_prices(df, db_path)

        with get_db(db_path) as conn:
            for d in dates[-50:]:
                ds = d.strftime("%Y-%m-%d")
                conn.execute(
                    "INSERT OR IGNORE INTO signals (ticker, date, rsi_14, sma_20, sma_50, sma_200) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("SPY", ds, 55.0, 480.0, 470.0, 440.0),
                )

        upsert_macro(
            [
                {"indicator": "vix", "date": today, "value": 18.0, "source": "test"},
                {"indicator": "fear_greed", "date": today, "value": 55.0, "source": "test"},
                {"indicator": "sp500_yoy", "date": today, "value": 15.0, "source": "test"},
                {"indicator": "gdp_growth", "date": today, "value": 2.5, "source": "test"},
                {"indicator": "unemployment", "date": today, "value": 3.8, "source": "test"},
                # macro_market gate 입력 (#1180) — 그룹 전체 부재는 FAIL 이라 fresh 하게 seed
                {"indicator": "us_10y_yield", "date": today, "value": 4.2, "source": "test"},
                {"indicator": "us_2y_yield", "date": today, "value": 3.9, "source": "test"},
                {"indicator": "us_3m_yield", "date": today, "value": 4.0, "source": "test"},
                {"indicator": "put_call_ratio", "date": today, "value": 0.9, "source": "test"},
            ],
            db_path,
        )

        # consensus freshness (#1180 stale gate) — verdict gate 입력이라 fresh 하게 seed.
        # source IS NULL = 합의 산출물 (freshness.py consensus 정책 참조).
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence) VALUES (?, ?, ?, ?)",
                (today, "AAPL", "BUY", 70),
            )
        return db_path

    def test_verdict_levels(self, rich_db):
        """rich_db로 dashboard 빌드 — verdict_level 확인 (입력이 fresh 하므로 stale 아님)."""
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()
        assert result["verdict_level"] in ("aggressive", "neutral", "cautious", "defensive")
        assert result["verdict_stale_inputs"] == []
        assert isinstance(result["alerts"], list)
        assert isinstance(result["actions"], list)

    def test_gate_score_field(self, rich_db):
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()
        assert "gate_score" in result


class TestDashboardInternals:
    def test_get_allocation(self):
        from nuri.api.routes.dashboard import _get_allocation

        result = _get_allocation("bull_low_vol")
        assert "long" in result
        assert "short" in result
        assert "cash" in result

    def test_get_allocation_unknown(self):
        from nuri.api.routes.dashboard import _get_allocation

        result = _get_allocation("unknown_regime")
        assert "long" in result


class TestDashboardDeeper:
    @pytest.fixture()
    def full_db(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod

        path = tmp_path / "test.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "AAPL",
                    "quantity": 10,
                    "avg_price": 190,
                    "currency": "USD",
                    "sector": "Tech",
                },
                {
                    "account": "test",
                    "ticker": "NVDA",
                    "quantity": 5,
                    "avg_price": 130,
                    "currency": "USD",
                    "sector": "Semiconductor",
                },
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 8,
                    "avg_price": 250,
                    "currency": "USD",
                    "sector": "SectorA",
                },
            ],
            path,
        )
        dates = pd.date_range("2024-06-01", periods=500, freq="B")
        rows = []
        for t in ["SPY", "AAPL", "NVDA", "TSLA"]:
            base = {"SPY": 450, "AAPL": 170, "NVDA": 120, "TSLA": 200}[t]
            for i, d in enumerate(dates):
                p = base + i * 0.2 + np.sin(i / 20) * 5
                rows.append(
                    {
                        "ticker": t,
                        "date": d.strftime("%Y-%m-%d"),
                        "open": p,
                        "high": p + 3,
                        "low": p - 2,
                        "close": p + 1,
                        "volume": 50000000,
                        "adj_close": p + 1,
                    }
                )
        upsert_prices(pd.DataFrame(rows), path)
        macro = []
        for i, d in enumerate(dates):
            ds = d.strftime("%Y-%m-%d")
            macro.append({"indicator": "vix", "date": ds, "value": 15 + np.sin(i / 30) * 8, "source": "test"})
            macro.append({"indicator": "fear_greed", "date": ds, "value": 50 + np.sin(i / 25) * 30, "source": "test"})
        upsert_macro(macro, path)
        return path

    def test_dashboard_with_portfolio(self, full_db, tmp_path, monkeypatch):
        import nuri.core.portfolio_sync as sync_mod

        monkeypatch.setattr(sync_mod, "CONFIG_PATH", tmp_path / "p.yaml")

        from nuri.api.main import app

        c = TestClient(app)
        r = c.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()
        assert "verdict" in data
        assert "regime" in data

    def test_timeline(self, client):
        r = client.get("/api/pipeline/timeline")
        assert r.status_code == 200


class TestDashboardAPI_R22:
    @pytest.fixture()
    def _client(self, db_path, monkeypatch, _seed_recommendations, _seed_positions):
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        import nuri.api.routes.dashboard as dash_mod

        dash_mod._cache["data"] = None
        dash_mod._cache["timestamp"] = 0

        from nuri.api.main import app

        return TestClient(app)

    def test_dashboard_returns_data(self, _client, monkeypatch):
        """Dashboard endpoint returns valid JSON with expected keys."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(
            dash_mod,
            "_get_cached_regime",
            lambda: {
                "regime": "bull_low_vol",
                "trend": "bull",
                "volatility": "low",
                "confidence": 80,
                "vix": 15.0,
                "fear_greed": 60,
            },
        )
        monkeypatch.setattr(dash_mod, "_get_macro", lambda: {"score": 65, "interpretation": "Positive"})
        monkeypatch.setattr(dash_mod, "_get_allocation", lambda r: {"long": 70, "short": 10, "cash": 20})
        monkeypatch.setattr(dash_mod, "_get_active_alerts", lambda: [])
        monkeypatch.setattr(dash_mod, "_get_gate_score", lambda: 80)
        monkeypatch.setattr(dash_mod, "_get_freshness", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_pipeline_status", lambda: {})
        # stale gate (#1180) 는 전용 테스트에서 잠금 — 여기선 하위 분기만 본다
        monkeypatch.setattr(dash_mod, "_get_stale_verdict_inputs", lambda: [])

        resp = _client.get("/api/dashboard")
        assert resp.status_code == 200
        data = resp.json()
        assert "verdict" in data
        assert "regime" in data
        assert "actions" in data

    def test_dashboard_cache(self, _client, monkeypatch):
        """Second call within TTL returns cached data."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(
            dash_mod,
            "_get_cached_regime",
            lambda: {
                "regime": "sideways_high_vol",
                "trend": "sideways",
                "confidence": 50,
            },
        )
        monkeypatch.setattr(dash_mod, "_get_macro", lambda: {"score": 45, "interpretation": "Neutral"})
        monkeypatch.setattr(dash_mod, "_get_allocation", lambda r: {"long": 30, "short": 20, "cash": 50})
        monkeypatch.setattr(dash_mod, "_get_active_alerts", lambda: [])
        monkeypatch.setattr(dash_mod, "_get_gate_score", lambda: 50)
        monkeypatch.setattr(dash_mod, "_get_freshness", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_pipeline_status", lambda: {})
        # stale gate (#1180) 는 전용 테스트에서 잠금 — 여기선 하위 분기만 본다
        monkeypatch.setattr(dash_mod, "_get_stale_verdict_inputs", lambda: [])

        resp1 = _client.get("/api/dashboard")
        resp2 = _client.get("/api/dashboard")
        assert resp1.json()["verdict"] == resp2.json()["verdict"]

    def test_dashboard_bear_defensive(self, _client, monkeypatch):
        """Bear regime produces defensive verdict."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(
            dash_mod,
            "_get_cached_regime",
            lambda: {
                "regime": "bear_high_vol",
                "trend": "bear",
                "confidence": 70,
            },
        )
        monkeypatch.setattr(dash_mod, "_get_macro", lambda: {"score": 25, "interpretation": "Bearish"})
        monkeypatch.setattr(dash_mod, "_get_allocation", lambda r: {"long": 10, "short": 40, "cash": 50})
        monkeypatch.setattr(dash_mod, "_get_active_alerts", lambda: [])
        monkeypatch.setattr(dash_mod, "_get_gate_score", lambda: 30)
        monkeypatch.setattr(dash_mod, "_get_freshness", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_pipeline_status", lambda: {})
        # stale gate (#1180) 는 전용 테스트에서 잠금 — 여기선 하위 분기만 본다
        monkeypatch.setattr(dash_mod, "_get_stale_verdict_inputs", lambda: [])

        dash_mod._cache["data"] = None
        dash_mod._cache["timestamp"] = 0

        resp = _client.get("/api/dashboard")
        data = resp.json()
        assert data["verdict_level"] == "defensive"

    def test_dashboard_sells_more_than_buys(self, _client, db_path, monkeypatch):
        """When SELL actions > BUY actions, verdict = cautious."""
        import nuri.api.routes.dashboard as dash_mod

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "TSLA", "SELL", 0.90, "bear_high_vol", "signal"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "GOOG", "SELL", 0.85, "bear_high_vol", "signal"),
            )

        monkeypatch.setattr(
            dash_mod,
            "_get_cached_regime",
            lambda: {
                "regime": "sideways_low_vol",
                "trend": "sideways",
                "confidence": 50,
            },
        )
        monkeypatch.setattr(dash_mod, "_get_macro", lambda: {"score": 55, "interpretation": "Neutral"})
        monkeypatch.setattr(dash_mod, "_get_allocation", lambda r: {"long": 40, "short": 20, "cash": 40})
        monkeypatch.setattr(dash_mod, "_get_active_alerts", lambda: [])
        monkeypatch.setattr(dash_mod, "_get_gate_score", lambda: 50)
        monkeypatch.setattr(dash_mod, "_get_freshness", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_pipeline_status", lambda: {})
        # stale gate (#1180) 는 전용 테스트에서 잠금 — 여기선 하위 분기만 본다
        monkeypatch.setattr(dash_mod, "_get_stale_verdict_inputs", lambda: [])

        dash_mod._cache["data"] = None
        dash_mod._cache["timestamp"] = 0

        resp = _client.get("/api/dashboard")
        data = resp.json()
        assert data["verdict_level"] in ("cautious", "neutral", "defensive")


class TestDashboardHelpers:
    """Test individual _build helper functions."""

    def test_get_cached_regime_failure(self, monkeypatch):
        """_get_cached_regime returns fallback when classify_regime raises."""
        import nuri.api.routes.dashboard as dash_mod

        def _raise():
            raise RuntimeError("test error")

        monkeypatch.setattr("nuri.quant.regime.classifier.classify_regime", _raise)
        result = dash_mod._get_cached_regime()
        assert result["regime"] == "unknown"

    def test_get_macro_failure(self, monkeypatch):
        """_get_macro returns fallback when compute_macro_score raises."""
        import nuri.api.routes.dashboard as dash_mod

        def _raise():
            raise RuntimeError("no data")

        monkeypatch.setattr("nuri.quant.regime.macro_score.compute_macro_score", _raise)
        result = dash_mod._get_macro()
        assert result["score"] == 50

    def test_get_allocation_unknown_regime(self):
        """_get_allocation returns defaults for unknown regime."""
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_allocation("nonexistent_regime")
        assert "cash" in result

    def test_get_freshness_failure(self, monkeypatch):
        """_get_freshness returns {} on exception."""
        import nuri.api.routes.dashboard as dash_mod

        def bad():
            raise RuntimeError("fail")

        monkeypatch.setattr("nuri.core.freshness.check_all_freshness", bad)
        result = dash_mod._get_freshness()
        assert result == {}

    def test_get_pipeline_status_failure(self, monkeypatch):
        """_get_pipeline_status returns {} on exception."""
        import nuri.api.routes.dashboard as dash_mod

        def bad():
            raise RuntimeError("fail")

        monkeypatch.setattr("nuri.core.events.get_pipeline_status", bad)
        result = dash_mod._get_pipeline_status()
        assert result == {}


class TestGetLatestActions:
    def test_no_recommendations(self, db_path, monkeypatch):
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)
        result = dash_mod._get_latest_actions()
        assert result == []

    def test_with_recommendations(self, db_path, _seed_recommendations, monkeypatch):
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)
        result = dash_mod._get_latest_actions()
        assert isinstance(result, list)

    def test_low_confidence_filtered(self, db_path, monkeypatch):
        """Low confidence recommendations are filtered out."""
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "AAPL", "BUY", 0.30, "bull_low_vol", "weak_signal"),
            )

        result = dash_mod._get_latest_actions()
        assert all(a.get("confidence", 0) >= 50 for a in result if a["action"] == "BUY")


class TestGetActiveAlerts:
    def test_with_portfolio_stop(self, monkeypatch):
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(
            "nuri.analysis.risk.analyze_risk",
            lambda: {
                "portfolio_stop_triggered": True,
                "max_drawdown_pct": -12.0,
                "stop_loss_alerts": [{"ticker": "TSLA", "pnl_pct": -25.0}],
            },
        )
        monkeypatch.setattr("nuri.trading.engine.memory.detect_drift", lambda: [])
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", lambda: [])

        alerts = dash_mod._get_active_alerts()
        assert len(alerts) >= 1
        assert any("손절선" in a["message"] for a in alerts)

    def test_all_failures_graceful(self, monkeypatch):
        import nuri.api.routes.dashboard as dash_mod

        def fail():
            raise RuntimeError("mock fail")

        monkeypatch.setattr("nuri.analysis.risk.analyze_risk", fail)
        monkeypatch.setattr("nuri.trading.engine.memory.detect_drift", fail)
        monkeypatch.setattr("nuri.trading.engine.conflicts.detect_conflicts", fail)

        alerts = dash_mod._get_active_alerts()
        assert alerts == []


class TestDashboard_R27:
    """Tests for nuri/api/routes/dashboard.py."""

    def test_get_allocation_unknown_regime(self):
        """_get_allocation with unknown regime returns defaults."""
        from nuri.api.routes.dashboard import _get_allocation

        result = _get_allocation("totally_unknown_regime")
        assert "long" in result
        assert "cash" in result

    def test_get_cached_regime_exception(self, monkeypatch):
        """_get_cached_regime handles exception."""
        monkeypatch.setattr(
            "nuri.quant.regime.classifier.classify_regime",
            MagicMock(side_effect=Exception("test error")),
        )
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_cached_regime()
        assert result["regime"] == "unknown"

    def test_get_freshness(self, monkeypatch):
        """_get_freshness returns dict.

        mock 의 키는 `"key"` — 실제 check_all_freshness 반환 형태다. 예전 mock 이
        `"table"` 로 돼 있어서 프로덕션의 d["table"] 버그(항상 {} 반환)를 오히려
        잠그고 있었다 (#1180). 실 데이터 형태 잠금은 TestDashboardFreshness.
        """
        monkeypatch.setattr(
            "nuri.core.freshness.check_all_freshness",
            MagicMock(return_value=[{"key": "prices", "age_hours": 5, "status": "PASS"}]),
        )
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_freshness()
        assert "prices" in result

    def test_get_freshness_exception(self, monkeypatch):
        """_get_freshness handles exception."""
        monkeypatch.setattr(
            "nuri.core.freshness.check_all_freshness",
            MagicMock(side_effect=Exception("test")),
        )
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_freshness()
        assert result == {}

    def test_get_pipeline_status_exception(self, monkeypatch):
        """_get_pipeline_status handles exception."""
        monkeypatch.setattr(
            "nuri.core.events.get_pipeline_status",
            MagicMock(side_effect=Exception("test")),
        )
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_pipeline_status()
        assert result == {}

    def test_get_latest_actions_empty(self):
        """_get_latest_actions returns empty list with no recommendation data."""
        import nuri.api.routes.dashboard as dash_mod

        result = dash_mod._get_latest_actions()
        assert isinstance(result, list)


class TestTickerAccountMap:
    """Tests for _get_ticker_account_map()."""

    def test_empty_portfolio(self, db_path):
        """Empty portfolio returns empty mapping."""
        from nuri.api.routes.dashboard import _get_ticker_account_map

        result = _get_ticker_account_map()
        assert result == {}

    def test_single_account(self, db_path, _seed_portfolio):
        """Portfolio entries in same account are mapped correctly."""
        from nuri.api.routes.dashboard import _get_ticker_account_map

        result = _get_ticker_account_map()
        assert result["AAPL"] == "test"
        assert result["MSFT"] == "test"

    def test_multiple_accounts(self, db_path):
        """Tickers in different accounts get correct mapping; first account wins for dupes."""
        from nuri.api.routes.dashboard import _get_ticker_account_map

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("alpha", "AAPL", 10, 150.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("beta", "MSFT", 5, 300.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("beta", "AAPL", 20, 160.0, "USD", "Tech"),
            )
        result = _get_ticker_account_map()
        # ORDER BY account → 'alpha' comes before 'beta', so AAPL maps to 'alpha'
        assert result["AAPL"] == "alpha"
        assert result["MSFT"] == "beta"

    def test_kr_tickers_included(self, db_path):
        """Korean tickers (.KS suffix) are included in the mapping."""
        from nuri.api.routes.dashboard import _get_ticker_account_map

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("pension", "005930.KS", 100, 70000, "KRW", "Tech"),
            )
        result = _get_ticker_account_map()
        assert result["005930.KS"] == "pension"


class TestAccountLabels:
    """Tests for _get_account_labels()."""

    def test_happy_path(self, monkeypatch):
        """YAML with strategy fields maps to correct labels."""
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "main_account": {"strategy": "core", "tickers": []},
                "swing_account": {"strategy": "swing", "tickers": []},
                "pension_account": {"strategy": "pension", "tickers": []},
                "longterm_account": {"strategy": "longterm", "tickers": []},
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result["main_account"] == "Main"
        assert result["swing_account"] == "Sub"
        assert result["pension_account"] == "Pension"
        assert result["longterm_account"] == "Long"

    def test_duplicate_strategy_gets_numbered(self, monkeypatch):
        """Two accounts with same strategy get numbered labels (Main, Main 2)."""
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "acc_a": {"strategy": "core"},
                "acc_b": {"strategy": "core"},
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result["acc_a"] == "Main"
        assert result["acc_b"] == "Main 2"

    def test_unknown_strategy_uses_title(self, monkeypatch):
        """Strategy not in _STRATEGY_LABELS gets Title-cased."""
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "custom_acc": {"strategy": "experimental"},
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result["custom_acc"] == "Experimental"

    def test_custom_label_field_overrides_strategy(self, monkeypatch):
        """#214 polish: `label` field in portfolio.yaml overrides the strategy default.

        Lets users put custom display names (e.g. 'Toss', '메인 계좌') in their
        own gitignored yaml without any personal data reaching the code.
        """
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "acc_alpha": {"strategy": "core", "label": "Brokerage Alpha"},
                "acc_beta": {"strategy": "long_term", "label": "Brokerage Beta"},
                "acc_default": {"strategy": "core"},  # no label → falls back to Main
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        # Custom labels used verbatim
        assert result["acc_alpha"] == "Brokerage Alpha"
        assert result["acc_beta"] == "Brokerage Beta"
        # Account without `label` falls back to strategy default
        assert result["acc_default"] == "Main"

    def test_empty_label_falls_back_to_strategy(self, monkeypatch):
        """Empty string or whitespace in `label` falls back to strategy default."""
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "acc_empty": {"strategy": "core", "label": ""},
                "acc_whitespace": {"strategy": "swing", "label": "   "},
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result["acc_empty"] == "Main"
        assert result["acc_whitespace"] == "Sub"

    def test_missing_strategy_defaults_to_core(self, monkeypatch):
        """Account without strategy field defaults to 'core' -> 'Main'."""
        from nuri.api.routes.dashboard import _get_account_labels

        mock_yaml = {
            "accounts": {
                "no_strategy_acc": {"tickers": ["AAPL"]},
            }
        }

        import builtins

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO(yaml.dump(mock_yaml))
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result["no_strategy_acc"] == "Main"

    def test_file_not_found_returns_empty(self, monkeypatch):
        """When portfolio.yaml does not exist, returns empty dict."""
        import builtins

        from nuri.api.routes.dashboard import _get_account_labels

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                raise FileNotFoundError("no such file")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        assert result == {}

    def test_malformed_yaml_returns_empty(self, monkeypatch):
        """Malformed YAML returns empty dict (exception path)."""
        import builtins

        from nuri.api.routes.dashboard import _get_account_labels

        original_open = builtins.open

        def mock_open(path, *args, **kwargs):
            if "portfolio.yaml" in str(path):
                from io import StringIO

                return StringIO("not: [valid: yaml: {{")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", mock_open)
        result = _get_account_labels()
        # yaml.safe_load may parse this or raise; either way should not crash
        assert isinstance(result, dict)


class TestAccountValues:
    """Tests for _get_account_values()."""

    def test_empty_portfolio(self, db_path, monkeypatch):
        """Empty portfolio returns empty list."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {})
        result = dash_mod._get_account_values(exchange_rate=1300)
        assert result == []

    def test_usd_tickers(self, db_path, _seed_portfolio, _seed_prices, monkeypatch):
        """USD tickers have value = close * quantity."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"test": "Main"})
        result = dash_mod._get_account_values(exchange_rate=1300)
        assert len(result) == 1
        assert result[0]["account"] == "Main"
        assert result[0]["value"] > 0

    def test_kr_ticker_divided_by_exchange_rate(self, db_path, monkeypatch):
        """Korean .KS tickers are divided by exchange rate to convert to USD."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"kr_acc": "Pension"})

        # Insert KR portfolio entry and price
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("kr_acc", "005930.KS", 100, 70000, "KRW", "Tech"),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("005930.KS", "2025-04-01", 69000, 71000, 68000, 70000, 5000000, 70000),
            )
        result = dash_mod._get_account_values(exchange_rate=1400)
        assert len(result) == 1
        assert result[0]["account"] == "Pension"
        # 70000 * 100 / 1400 = 5000.0
        assert result[0]["value"] == 5000.0

    def test_exchange_rate_none_makes_krw_account_unknown(self, db_path, monkeypatch):
        """환율이 없으면 원화 계좌의 평가액은 **미상**이다 (#1284).

        예전 이름은 `test_exchange_rate_none_uses_fallback` 이었고, 지어낸 1400 으로
        환산한 5000.0 을 잠그고 있었다 — 제거 대상 동작을 테스트가 지키던 자리다.
        """
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"kr_acc": "Brokerage Alpha"})

        # 합성 종목 — 실제 보유와 무관 (public repo, `tests/CLAUDE.md` privacy).
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("kr_acc", "999999.KS", 100, 70000, "KRW", "Tech"),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("999999.KS", "2025-04-01", 69000, 71000, 68000, 70000, 5000000, 70000),
            )
        result = dash_mod._get_account_values(exchange_rate=None)
        assert len(result) == 1
        assert result[0]["value"] is None, "지어낸 환율로 원화 계좌를 환산했다"

    def test_exchange_rate_none_leaves_usd_account_exact(self, db_path, monkeypatch):
        """대조군 — 환율이 없어도 **달러 전용 계좌는 정확하다**. 일괄 None 은 과잉이다."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"us_acc": "Brokerage Beta"})

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("us_acc", "ZZZZ", 10, 100.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("ZZZZ", "2025-04-01", 100, 100, 100, 200.0, 1000, 200.0),
            )
        result = dash_mod._get_account_values(exchange_rate=None)
        assert len(result) == 1
        assert result[0]["value"] == 2000.0, "환율과 무관한 달러 계좌까지 미상으로 지웠다"

    def test_mixed_accounts_sorted_descending(self, db_path, monkeypatch):
        """Multiple accounts are sorted by value descending."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"big": "Main", "small": "Sub"})

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("big", "AAPL", 100, 150.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("small", "MSFT", 1, 300.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("AAPL", "2025-04-01", 149, 151, 148, 150, 1000000, 150),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("MSFT", "2025-04-01", 299, 301, 298, 300, 800000, 300),
            )
        result = dash_mod._get_account_values(exchange_rate=1400)
        assert len(result) == 2
        # big: 150 * 100 = 15000, small: 300 * 1 = 300
        assert result[0]["account"] == "Main"
        assert result[0]["value"] > result[1]["value"]

    def test_unlabeled_account_uses_raw_name(self, db_path, monkeypatch):
        """Account not in labels dict falls back to raw account name."""
        import nuri.api.routes.dashboard as dash_mod

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {})

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("unknown_acc", "AAPL", 10, 150.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume, adj_close) VALUES (?,?,?,?,?,?,?,?)",
                ("AAPL", "2025-04-01", 149, 151, 148, 150, 1000000, 150),
            )
        result = dash_mod._get_account_values(exchange_rate=1400)
        assert len(result) == 1
        assert result[0]["account"] == "unknown_acc"


class TestUpcomingEvents:
    """Tests for _get_upcoming_events()."""

    def test_empty_events_table(self, db_path):
        """빈 events 테이블은 빈 리스트 반환."""
        from nuri.api.routes.dashboard import _get_upcoming_events

        result = _get_upcoming_events()
        assert result == []

    def test_events_within_14_days(self, db_path):
        """14일 이내 이벤트가 date 순으로 반환."""
        from nuri.api.routes.dashboard import _get_upcoming_events
        from nuri.core.timezone import kst_now

        now = kst_now()
        d1 = now.strftime("%Y-%m-%d")
        d2 = (now + timedelta(days=3)).strftime("%Y-%m-%d")
        d3 = (now + timedelta(days=7)).strftime("%Y-%m-%d")

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (d3, "earnings", "AAPL", "Apple earnings", 3),
            )
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (d1, "fomc", None, "FOMC meeting", 5),
            )
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (d2, "dividend", "MSFT", "MSFT ex-div", 2),
            )

        result = _get_upcoming_events()
        assert len(result) == 3
        # date 순 정렬 확인
        assert result[0]["date"] == d1
        assert result[1]["date"] == d2
        assert result[2]["date"] == d3

    def test_events_beyond_14_days_excluded(self, db_path):
        """14일 이후 이벤트는 제외."""
        from nuri.api.routes.dashboard import _get_upcoming_events
        from nuri.core.timezone import kst_now

        now = kst_now()
        future = (now + timedelta(days=30)).strftime("%Y-%m-%d")
        within = (now + timedelta(days=5)).strftime("%Y-%m-%d")

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (future, "earnings", "NVDA", "NVDA earnings", 3),
            )
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (within, "fomc", None, "FOMC decision", 5),
            )

        result = _get_upcoming_events()
        assert len(result) == 1
        assert result[0]["date"] == within
        assert result[0]["event_type"] == "fomc"

    def test_past_events_excluded(self, db_path):
        """과거 이벤트는 제외."""
        from nuri.api.routes.dashboard import _get_upcoming_events
        from nuri.core.timezone import kst_now

        now = kst_now()
        past = (now - timedelta(days=3)).strftime("%Y-%m-%d")

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO events (date, event_type, ticker, description, importance) VALUES (?,?,?,?,?)",
                (past, "earnings", "TSLA", "Past event", 2),
            )

        result = _get_upcoming_events()
        assert result == []

    def test_exception_returns_empty_list(self, db_path, monkeypatch):
        """DB 오류 시 빈 리스트 반환."""
        import nuri.api.routes.dashboard as dash_mod

        def bad_query(*args, **kwargs):
            raise RuntimeError("DB error")

        monkeypatch.setattr("nuri.core.db.query", bad_query)
        result = dash_mod._get_upcoming_events()
        assert result == []


class TestLatestActionsAccountField:
    """Tests that _get_latest_actions() includes the account field."""

    def test_buy_action_has_account(self, db_path, monkeypatch):
        """BUY action includes account label from portfolio mapping."""
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        # Insert portfolio entry for AAPL
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("main_acc", "AAPL", 10, 150.0, "USD", "Tech"),
            )
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "AAPL", "BUY", 0.80, "bull_low_vol", "rsi_oversold"),
            )

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"main_acc": "Main"})
        result = dash_mod._get_latest_actions()
        buys = [a for a in result if a["action"] == "BUY"]
        assert len(buys) >= 1
        assert buys[0]["account"] == "Main"

    def test_sell_action_has_account(self, db_path, monkeypatch):
        """SELL action includes account label from portfolio mapping."""
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO portfolio (account, ticker, quantity, avg_price, currency, sector) VALUES (?,?,?,?,?,?)",
                ("swing_acc", "TSLA", 8, 250.0, "USD", "Auto"),
            )
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "TSLA", "SELL", 0.90, "bear_high_vol", "macd_dead"),
            )

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {"swing_acc": "Sub"})
        result = dash_mod._get_latest_actions()
        sells = [a for a in result if a["action"] == "SELL"]
        assert len(sells) >= 1
        assert sells[0]["account"] == "Sub"

    def test_action_without_portfolio_entry_has_empty_account(self, db_path, monkeypatch):
        """Ticker not in portfolio gets empty string for account."""
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2025-04-01", "GOOG", "BUY", 0.85, "bull_low_vol", "rsi_oversold"),
            )

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {})
        result = dash_mod._get_latest_actions()
        buys = [a for a in result if a["action"] == "BUY"]
        assert len(buys) >= 1
        assert buys[0]["account"] == ""


class TestLatestActionsScoringDetail:
    """A-2b — /dashboard `_get_latest_actions` 가 scoring_detail + agent_verdicts
    컬럼을 pass-through. Frontend (A-2c) 가 actions card 에서 agent breakdown
    및 basis_action 을 시각화할 때 필수.
    """

    def test_latest_actions_passes_scoring_detail(self, db_path, monkeypatch):
        """recommendations row 의 scoring_detail JSON 이 response dict 에 파싱돼 포함."""
        import json as _json

        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        scoring = {
            "source": "consensus",
            "schema_version": 1,
            "basis_action": "BUY",
            "final_action_source": "weighted_sum",
            "contributions": [{"agent_name": "technical", "counted_for_basis_action": True}],
        }
        verdicts = [{"agent_name": "technical", "action": "BUY", "confidence": 75}]
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals, scoring_detail, agent_verdicts) VALUES (?,?,?,?,?,?,?,?)",
                (
                    "2026-04-18",
                    "TSLA",
                    "BUY",
                    0.85,
                    "bull_low_vol",
                    '{"reasoning": "test", "agreement_rate": 0.8}',
                    _json.dumps(scoring),
                    _json.dumps(verdicts),
                ),
            )

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_ticker_account_map", lambda: {})
        result = dash_mod._get_latest_actions()

        buys = [a for a in result if a["action"] == "BUY"]
        assert buys, "BUY row 가 최소 1 개 반환"
        first = buys[0]
        assert "scoring_detail" in first, (
            "A-2b regression: dashboard action dict 에 scoring_detail 누락 — frontend 가 agent breakdown 조회 불가"
        )
        assert first["scoring_detail"] is not None
        assert first["scoring_detail"]["source"] == "consensus"
        assert first["scoring_detail"]["basis_action"] == "BUY"
        assert first["agent_verdicts"] == verdicts

    def test_latest_actions_handles_null_scoring_detail(self, db_path, monkeypatch):
        """scoring_detail NULL (legacy row) → response 에 None 으로 graceful."""
        import nuri.api.routes.dashboard as dash_mod
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) VALUES (?,?,?,?,?,?)",
                ("2026-04-18", "NVDA", "BUY", 0.6, "bull", "{}"),
            )

        monkeypatch.setattr(dash_mod, "_get_account_labels", lambda: {})
        monkeypatch.setattr(dash_mod, "_get_ticker_account_map", lambda: {})
        result = dash_mod._get_latest_actions()
        buys = [a for a in result if a["action"] == "BUY"]
        assert buys
        assert buys[0]["scoring_detail"] is None
        assert buys[0]["agent_verdicts"] is None


class TestDashboardHelperExceptions:
    """Lock-tests for exception fallback paths (lines 161-162, 168, 192-193, 320-322, 430-431, 458-459, 468-469)."""

    def test_get_allocation_exception_fallback(self, monkeypatch):
        """REGIME_ALLOCATION lookup 실패 → default cash=100 (lines 161-162)."""
        import nuri.api.routes.dashboard as dash_mod

        # Force REGIME_ALLOCATION import to raise. Easier: monkeypatch the
        # module so .get() raises.
        class BadDict:
            def get(self, k, default=None):
                raise RuntimeError("boom")

        monkeypatch.setattr(
            "nuri.trading.strategy.longshort.REGIME_ALLOCATION",
            BadDict(),
        )
        result = dash_mod._get_allocation("bull")
        assert result == {"long": 0, "short": 0, "cash": 100}

    def test_extract_reason_empty(self):
        """signals 빈 문자열 → ('', None) (line 168)."""
        from nuri.api.routes.dashboard import _extract_reason

        assert _extract_reason(None) == ("", None)
        assert _extract_reason("") == ("", None)

    def test_parse_json_field_invalid(self):
        """parse 실패 → None (lines 192-193)."""
        from nuri.api.routes.dashboard import _parse_json_field

        assert _parse_json_field("not json {") is None
        assert _parse_json_field(None) is None

    def test_get_latest_actions_query_exception(self, monkeypatch):
        """query 실패 → [] (lines 320-322)."""
        import nuri.api.routes.dashboard as dash_mod

        def boom(*a, **kw):
            raise RuntimeError("db down")

        # patch both helpers used inside _get_latest_actions
        monkeypatch.setattr("nuri.core.db.query", boom)
        result = dash_mod._get_latest_actions()
        assert result == []

    def test_get_gate_score_exception(self, monkeypatch):
        """check_gate raise → 0 (lines 430-431)."""
        import nuri.api.routes.dashboard as dash_mod

        def boom():
            raise RuntimeError("gate fail")

        monkeypatch.setattr("nuri.trading.engine.gate.check_gate", boom)
        assert dash_mod._get_gate_score() == 0

    def test_get_active_alerts_drift_branch(self, monkeypatch):
        """detect_drift critical → drift alert (lines 458-459)."""
        from dataclasses import dataclass

        import nuri.api.routes.dashboard as dash_mod

        @dataclass
        class FakeDrift:
            signal_id: str = "sigA"
            status: str = "critical"

        monkeypatch.setattr("nuri.analysis.risk.analyze_risk", lambda: {})
        monkeypatch.setattr(
            "nuri.trading.engine.memory.detect_drift",
            lambda: [FakeDrift(), FakeDrift(signal_id="sigB")],
        )
        monkeypatch.setattr(
            "nuri.trading.engine.conflicts.detect_conflicts",
            lambda: [],
        )
        result = dash_mod._get_active_alerts()
        assert any("시그널 성과 급락" in a["message"] for a in result)

    def test_get_active_alerts_conflicts_branch(self, monkeypatch):
        """detect_conflicts non-empty → conflicts alert (lines 468-469)."""
        from dataclasses import dataclass

        import nuri.api.routes.dashboard as dash_mod

        @dataclass
        class FakeConflict:
            ticker: str = "AAPL"

        monkeypatch.setattr("nuri.analysis.risk.analyze_risk", lambda: {})
        monkeypatch.setattr("nuri.trading.engine.memory.detect_drift", lambda: [])
        monkeypatch.setattr(
            "nuri.trading.engine.conflicts.detect_conflicts",
            lambda: [FakeConflict()],
        )
        result = dash_mod._get_active_alerts()
        assert any("BUY/SELL 충돌" in a["message"] for a in result)


# ─── Phase 4 #616 statement coverage ──────────────────────────────────


class TestGetCashBalancesAppend:
    """dashboard.py L394: cash_usd 또는 cash_krw 가 있는 account → accounts_out append."""

    def test_cash_account_appended(self, tmp_path, monkeypatch):
        from pathlib import Path

        from nuri.api.routes import dashboard as dash_mod

        portfolio_yaml = tmp_path / "portfolio.yaml"
        portfolio_yaml.write_text(
            "accounts:\n"
            "  main:\n"
            "    strategy: core\n"
            "    cash_usd: 1000.0\n"
            "  toss:\n"
            "    strategy: swing\n"
            "    cash_krw: 1300000.0\n"
            "  empty:\n"
            "    strategy: pension\n",  # cash 0 → skip
            encoding="utf-8",
        )
        # _get_cash_balances 가 portfolio.yaml 경로 직접 사용 — Path 처리 필요
        # 함수 내부 hard-coded path 우회 어려움 → builtins.open redirect
        real_open = open

        def _opener(path, *a, **kw):
            if str(path).endswith("portfolio.yaml"):
                return real_open(portfolio_yaml, *a, **kw)
            return real_open(path, *a, **kw)

        monkeypatch.setattr("builtins.open", _opener)
        result = dash_mod._get_cash_balances(exchange_rate=1300.0)
        # main + toss 모두 append (cash > 0), empty 는 제외
        assert len(result["accounts"]) == 2
        assert result["total_cash_usd"] > 1000


class TestVerdictStaleGate:
    """#1180: verdict 는 stale 입력 위에서 "공격 가능" 을 내면 안 된다 (Surface rung)."""

    def test_stale_inputs_hold_the_verdict(self, db_path):
        """빈 DB(모든 gate 입력 FAIL) → verdict_level=stale + 근거 노출."""
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()
        assert result["verdict_level"] == "stale"
        assert "판단 보류" in result["verdict"]
        keys = {s["key"] for s in result["verdict_stale_inputs"]}
        from nuri.core.freshness import VERDICT_GATE_KEYS

        assert keys == set(VERDICT_GATE_KEYS)
        # 데이터 자체는 게이트되지 않는다 — Surface rung (액션/알림은 그대로 내려간다)
        assert "actions" in result and "alerts" in result

    def test_gate_failure_does_not_kill_the_dashboard(self, db_path, monkeypatch):
        """신선도 체크 자체가 죽어도 대시보드는 산다 (#894 관측이 본 작업을 게이트 금지)."""
        import nuri.api.routes.dashboard as dash_mod

        def _boom():
            raise RuntimeError("freshness check exploded")

        monkeypatch.setattr("nuri.core.freshness.stale_verdict_inputs", _boom)
        result = dash_mod._build_dashboard()
        assert result["verdict_stale_inputs"] == []
        assert result["verdict_level"] != "stale"


class TestDashboardFreshness:
    """#1180 회귀 잠금: _get_freshness 가 d["table"] 을 읽어 항상 {} 를 반환하던 버그."""

    def test_get_freshness_returns_every_policy(self, db_path):
        from nuri.api.routes.dashboard import _get_freshness
        from nuri.core.freshness import FRESHNESS_POLICIES

        result = _get_freshness()
        # 빈 DB 여도 정책마다 FAIL 항목이 나온다 — 빈 dict 는 키 이름 회귀다
        assert set(result) == set(FRESHNESS_POLICIES)
        for v in result.values():
            assert set(v) == {"age_hours", "status"}


class TestLatestActionsDecisionLink:
    """#1182: dashboard 액션도 actions.py 와 같은 계약 — decision_id + as_of."""

    def test_actions_carry_decision_id_and_as_of(self, db_path):
        from nuri.core.timezone import today_kst

        today = today_kst()
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, signals, alpha_action) "
                "VALUES (?, 'AAPL', 'BUY', 80, ?, 'LONG')",
                (today, '{"agreement_rate": 0.8, "reasoning": "test"}'),
            )
            cur = conn.execute(
                "INSERT INTO decisions (date, ticker, action, confidence) VALUES (?, 'AAPL', 'BUY', 80)",
                (today,),
            )
            decision_id = cur.lastrowid

        from nuri.api.routes.dashboard import _get_latest_actions

        actions = _get_latest_actions()
        assert actions, "BUY conf 80 은 표시 임계(50)를 넘어야 한다"
        aapl = next(a for a in actions if a["ticker"] == "AAPL")
        assert aapl["decision_id"] == decision_id
        assert aapl["as_of"] == today


class TestMarketIndices:
    """#1676: 시장 카드 머리글의 공식 지수 블록 — 미국은 macro, 한국은 prices."""

    @staticmethod
    def _bar(ticker: str, date: str, close: float) -> dict:
        return {
            "ticker": ticker,
            "date": date,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 0,
            "adj_close": close,
        }

    def test_reads_us_from_macro_and_kr_from_prices_with_change(self, db_path):
        from nuri.api.routes.dashboard import _get_market_indices

        upsert_macro(
            [
                {"indicator": "sp500", "date": "2026-01-01", "value": 1000.0, "source": "yfinance"},
                {"indicator": "sp500", "date": "2026-01-02", "value": 1010.0, "source": "yfinance"},
                {"indicator": "nasdaq_composite", "date": "2026-01-01", "value": 2000.0, "source": "yfinance"},
                {"indicator": "nasdaq_composite", "date": "2026-01-02", "value": 1950.0, "source": "yfinance"},
            ],
            db_path=db_path,
        )
        upsert_prices(
            pd.DataFrame([self._bar("KOSPI", "2026-01-01", 3000.0), self._bar("KOSPI", "2026-01-02", 3000.0)]),
            db_path=db_path,
        )

        by_key = {i["key"]: i for i in _get_market_indices(db_path=db_path)}

        assert by_key["sp500"] == {
            "key": "sp500",
            "label": "S&P 500",
            "close": 1010.0,
            "prev_close": 1000.0,
            "change_pct": 1.0,
            "date": "2026-01-02",
            "source": "yfinance",  # macro 행에 저장된 source 그대로 (#1682)
            "symbol": "^GSPC",
        }
        assert by_key["nasdaq"]["change_pct"] == -2.5
        assert by_key["kospi"]["change_pct"] == 0.0
        assert by_key["kospi"]["date"] == "2026-01-02"

    def test_change_is_against_the_previous_stored_observation_across_a_gap(self, db_path):
        """수집이 빠진 날이 있으면 변화율은 그 앞 관측 대비다 — 화면 문구도 '직전 관측' 이다."""
        from nuri.api.routes.dashboard import _get_market_indices

        upsert_prices(
            pd.DataFrame([self._bar("KOSPI", "2026-01-02", 3000.0), self._bar("KOSPI", "2026-01-06", 3030.0)]),
            db_path=db_path,
        )

        kospi = {i["key"]: i for i in _get_market_indices(db_path=db_path)}["kospi"]
        assert kospi["prev_close"] == 3000.0
        assert kospi["change_pct"] == 1.0
        assert kospi["date"] == "2026-01-06"

    def test_missing_data_is_null_and_shape_is_preserved(self, db_path):
        from nuri.api.routes.dashboard import _get_market_indices

        # KOSDAQ 은 한 행뿐 — 값은 있지만 변화율의 기준이 없다
        upsert_prices(pd.DataFrame([self._bar("KOSDAQ", "2026-01-02", 900.0)]), db_path=db_path)

        result = _get_market_indices(db_path=db_path)

        assert [i["key"] for i in result] == ["sp500", "nasdaq", "kospi", "kosdaq"]
        empty = {"close": None, "prev_close": None, "change_pct": None, "date": None}
        for item in result[:3]:
            assert {k: item[k] for k in empty} == empty
        assert result[3]["close"] == 900.0
        assert result[3]["prev_close"] is None
        assert result[3]["change_pct"] is None

    def test_zero_previous_value_does_not_divide(self, db_path):
        from nuri.api.routes.dashboard import _get_market_indices

        upsert_macro(
            [
                {"indicator": "sp500", "date": "2026-01-01", "value": 0.0, "source": "yfinance"},
                {"indicator": "sp500", "date": "2026-01-02", "value": 1000.0, "source": "yfinance"},
            ],
            db_path=db_path,
        )

        sp500 = _get_market_indices(db_path=db_path)[0]

        assert sp500["close"] == 1000.0
        assert sp500["change_pct"] is None

    def test_query_failure_degrades_to_nulls(self, tmp_path):
        """스키마 없는 DB — 실제 `no such table` 이 나도 4개 항목 shape 를 유지한다.

        (facade `query` 를 갈아끼우지 않는다 — tests/CLAUDE.md "facade 리더 재바인딩 금지")
        """
        from nuri.api.routes.dashboard import _get_market_indices

        result = _get_market_indices(db_path=tmp_path / "no_schema.db")

        assert len(result) == 4
        assert all(i["close"] is None and i["change_pct"] is None for i in result)

    def test_us_indices_come_from_macro_not_prices(self):
        """미국 지수를 prices 에 또 넣지 않는다 — `.KS`/`.KQ` 가 없는 이름은 US 종목 universe 로 샌다 (#710).

        prices 에서 읽는 지수는 `StockKRCollector.INDEX_TICKERS` 가 이미 쓰는 KOSPI/KOSDAQ 뿐이다.
        (여기서 stock_kr 를 import 하지 않는다 — 먼저 import 하면 tests/collectors/test_stock_kr.py 의
        pykrx 스텁이 순서에 따라 깨진다.)
        """
        from nuri.api.routes.dashboard import MARKET_INDICES

        tables = {key: (table, ident, symbol) for key, _, table, ident, symbol in MARKET_INDICES}
        assert tables == {
            "sp500": ("macro", "sp500", "^GSPC"),
            "nasdaq": ("macro", "nasdaq_composite", "^IXIC"),
            "kospi": ("prices", "KOSPI", "^KS11"),
            "kosdaq": ("prices", "KOSDAQ", "^KQ11"),
        }

    def test_dashboard_response_carries_market_indices(self, db_path):
        from nuri.api.routes.dashboard import _build_dashboard

        result = _build_dashboard()

        assert [i["key"] for i in result["market_indices"]] == ["sp500", "nasdaq", "kospi", "kosdaq"]


class TestMacroInputsProvenance:
    """#1682: 경제 여건 점수 입력 지표의 저장 출처·기준일 — 화면이 출처를 지어내지 않게 저장값을 그대로 낸다."""

    def test_latest_row_source_and_date_per_input(self, db_path):
        from nuri.api.routes.dashboard import MACRO_INPUTS, _get_macro_inputs

        upsert_macro(
            [
                {"indicator": "vix", "date": "2026-01-01", "value": 15.0, "source": "FRED"},
                {"indicator": "vix", "date": "2026-01-02", "value": 16.0, "source": "yfinance"},
                {"indicator": "cpi_yoy", "date": "2025-11-01", "value": 2.9, "source": "FRED"},
            ],
            db_path=db_path,
        )

        by_key = {i["key"]: i for i in _get_macro_inputs(db_path=db_path)}

        assert [i["key"] for i in _get_macro_inputs(db_path=db_path)] == list(MACRO_INPUTS)
        assert by_key["vix"] == {"key": "vix", "date": "2026-01-02", "source": "yfinance"}
        assert by_key["cpi_yoy"] == {"key": "cpi_yoy", "date": "2025-11-01", "source": "FRED"}
        assert by_key["unemployment"] == {"key": "unemployment", "date": None, "source": None}

    def test_unreadable_store_keeps_every_input_with_unknown_provenance(self, tmp_path, caplog):
        """조회가 실패해도 지표 목록은 그대로 나간다 — 출처를 지어내지 않고 null 로 두며, 실패는 로그로 남긴다."""
        import logging

        from nuri.api.routes.dashboard import MACRO_INPUTS, _get_macro_inputs

        no_macro = tmp_path / "no_macro_table.db"
        with get_db(no_macro) as conn:
            conn.execute("CREATE TABLE unrelated (x INTEGER)")

        with caplog.at_level(logging.ERROR, logger="nuri.api.routes.dashboard"):
            items = _get_macro_inputs(db_path=no_macro)

        assert items == [{"key": key, "date": None, "source": None} for key in MACRO_INPUTS]
        assert "macro input us_10y_yield 조회 실패" in caplog.text

    def test_inputs_match_what_the_macro_score_reads(self):
        """잠금 — 점수 계산이 읽는 지표와 화면의 출처 목록이 어긋나면 출처 표시가 거짓말이 된다."""
        import re
        from pathlib import Path

        from nuri.api.routes.dashboard import MACRO_INPUTS

        src = Path("nuri/quant/regime/macro_score.py").read_text(encoding="utf-8")
        read = set(re.findall(r'_get_latest_macro\("([a-z0-9_]+)"', src)) | set(
            re.findall(r'_get_macro_trend\("([a-z0-9_]+)"', src)
        )
        assert read == set(MACRO_INPUTS)
