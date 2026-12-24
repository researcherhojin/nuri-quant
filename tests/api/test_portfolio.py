"""Tests for portfolio — split from test_api_all.py."""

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


class TestPortfolio:
    def test_portfolio_empty(self, client):
        r = client.get("/api/portfolio")
        assert r.status_code == 200
        data = r.json()
        assert "holdings" in data
        assert "count" in data
        assert data["count"] == 0

    def test_portfolio_exposes_cash(self, client):
        """#213: /api/portfolio 응답이 cash 필드를 포함해야 함."""
        r = client.get("/api/portfolio")
        assert r.status_code == 200
        data = r.json()
        assert "cash" in data
        cash = data["cash"]
        assert "accounts" in cash
        assert "total_cash_usd" in cash
        assert isinstance(cash["accounts"], list)

    def test_holdings_and_cash_share_the_account_id(self, client, tmp_path, monkeypatch):
        """보유와 예수금이 같은 계좌 ID·라벨을 실어야 화면이 한 계좌로 묶는다.

        예전에는 보유가 ID, 예수금이 라벨만 실어 둘이 다르면 한 계좌가 둘로 갈라졌다.
        """
        import nuri.api.routes.dashboard as dash_mod

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "portfolio.yaml").write_text(
            "accounts:\n  sample:\n    label: Brokerage Alpha\n    cash_usd: 500.0\n"
            "  1:\n    label: Brokerage Beta\n    cash_usd: 100.0\n",
            encoding="utf-8",
        )
        fake_file = tmp_path / "l1" / "l2" / "l3" / "dashboard.py"
        monkeypatch.setattr(dash_mod, "__file__", str(fake_file))
        upsert_portfolio(
            [
                {
                    "account": account,
                    "ticker": "AAPL",
                    "quantity": 1,
                    "avg_price": 100.0,
                    "currency": "USD",
                    "sector": "Tech",
                }
                for account in ("sample", "demo", "1")
            ]
        )

        data = client.get("/api/portfolio").json()

        labels = {h["account"]: h["account_label"] for h in data["holdings"]}
        # 라벨이 없는 계좌는 ID 를 그대로 쓴다
        assert labels == {"sample": "Brokerage Alpha", "demo": "demo", "1": "Brokerage Beta"}
        assert [(c["account_id"], c["account"]) for c in data["cash"]["accounts"]] == [
            ("sample", "Brokerage Alpha"),
            ("1", "Brokerage Beta"),
        ]

    def test_portfolio_holdings_have_history_fields(self, client):
        """#214: 각 holding에 previous_close + sparkline_30d 필드가 있어야 함."""
        client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 180.0,
                "currency": "USD",
                "sector": "Tech",
            },
        )
        r = client.get("/api/portfolio")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        h = data["holdings"][0]
        assert "previous_close" in h
        assert "sparkline_30d" in h
        assert isinstance(h["sparkline_30d"], list)

    def test_add_holding(self, client):
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 180.0,
                "currency": "USD",
                "sector": "Tech",
            },
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r2 = client.get("/api/portfolio")
        assert r2.json()["count"] == 1

    def test_delete_holding(self, client):
        client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 180.0,
            },
        )
        r = client.delete("/api/portfolio/sample/AAPL")
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r2 = client.get("/api/portfolio")
        assert r2.json()["count"] == 0

    def test_delete_nonexistent(self, client):
        """존재하지 않는 종목 삭제 → 404."""
        r = client.delete("/api/portfolio/test/XXXX")
        assert r.status_code == 404

    def test_delete_invalid_account(self, client):
        """유효하지 않은 계좌명 → 400."""
        r = client.delete("/api/portfolio/fake/XXXX")
        assert r.status_code == 400

    def test_risk_graceful(self, client):
        """빈 DB에서도 에러 대신 에러 dict 반환."""
        r = client.get("/api/risk")
        assert r.status_code == 200


class TestEnrichWithHistory:
    """#214: _enrich_with_history — previous_close + sparkline_30d 주입."""

    def test_empty_holdings_noop(self):
        from nuri.api.routes.portfolio import _enrich_with_history

        holdings: list[dict] = []
        _enrich_with_history(holdings)
        assert holdings == []

    def test_missing_history_sets_none_and_empty_list(self, monkeypatch):
        """prices 테이블에 데이터 없으면 previous_close=None, sparkline_30d=[]."""
        import nuri.api.routes.portfolio as portfolio_mod

        monkeypatch.setattr(portfolio_mod, "query", lambda *args, **kwargs: [])
        holdings = [{"ticker": "ZZZ"}]
        portfolio_mod._enrich_with_history(holdings)
        assert holdings[0]["previous_close"] is None
        assert holdings[0]["sparkline_30d"] == []

    def test_with_history_populates_fields(self, monkeypatch):
        """여러 close 값 → previous_close는 두 번째 최신, sparkline은 오래된→최신."""
        import nuri.api.routes.portfolio as portfolio_mod

        mock_rows = [
            {"ticker": "AAPL", "date": "2026-04-10", "close": 180.0},
            {"ticker": "AAPL", "date": "2026-04-09", "close": 178.5},
            {"ticker": "AAPL", "date": "2026-04-08", "close": 177.0},
            {"ticker": "AAPL", "date": "2026-04-07", "close": 175.0},
        ]
        monkeypatch.setattr(portfolio_mod, "query", lambda *a, **kw: mock_rows)
        holdings = [{"ticker": "AAPL"}]
        portfolio_mod._enrich_with_history(holdings)
        assert holdings[0]["previous_close"] == 178.5
        assert holdings[0]["sparkline_30d"] == [175.0, 177.0, 178.5, 180.0]

    def test_sparkline_truncated_to_window(self, monkeypatch):
        """_SPARKLINE_DAYS 초과 데이터는 최근 window 크기만 유지 (#214 polish: 30 → 90)."""
        import nuri.api.routes.portfolio as portfolio_mod

        # Generate 120 rows (newest first) — more than the 90-day window
        mock_rows = [
            {"ticker": "AAPL", "date": f"2026-{((i - 1) // 31) + 1:02d}-{((i - 1) % 31) + 1:02d}", "close": 100.0 + i}
            for i in range(120, 0, -1)
        ]
        monkeypatch.setattr(portfolio_mod, "query", lambda *a, **kw: mock_rows)
        holdings = [{"ticker": "AAPL"}]
        portfolio_mod._enrich_with_history(holdings)
        assert len(holdings[0]["sparkline_30d"]) == portfolio_mod._SPARKLINE_DAYS
        assert len(holdings[0]["sparkline_30d"]) == 90

    def test_only_one_close_leaves_previous_none(self, monkeypatch):
        """가격 데이터가 1개뿐이면 previous_close는 None (delta 계산 불가)."""
        import nuri.api.routes.portfolio as portfolio_mod

        monkeypatch.setattr(
            portfolio_mod,
            "query",
            lambda *a, **kw: [
                {"ticker": "NEW", "date": "2026-04-10", "close": 50.0},
            ],
        )
        holdings = [{"ticker": "NEW"}]
        portfolio_mod._enrich_with_history(holdings)
        assert holdings[0]["previous_close"] is None
        assert holdings[0]["sparkline_30d"] == [50.0]

    def test_holdings_with_no_tickers_early_return(self, monkeypatch):
        """holdings에 유효한 ticker가 하나도 없으면 early return (portfolio.py line 149 guard)."""
        import nuri.api.routes.portfolio as portfolio_mod

        called = []
        monkeypatch.setattr(portfolio_mod, "query", lambda *a, **kw: called.append(1) or [])
        # 모든 엔트리가 empty/missing ticker → tickers set은 빈 set
        holdings = [{}, {"ticker": ""}, {"ticker": None}]
        portfolio_mod._enrich_with_history(holdings)
        # DB query는 호출되지 않아야 함 (early return via `if not tickers`)
        assert called == []
        # holdings entries는 변경되지 않음
        for h in holdings:
            assert "previous_close" not in h
            assert "sparkline_30d" not in h


class TestPutEndpoint:
    def test_update_quantity(self, seeded_client):
        """수량 수정."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"quantity": 20})
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["updated"]["quantity"] == 20

        holdings = seeded_client.get("/api/portfolio").json()["holdings"]
        assert holdings[0]["quantity"] == 20

    def test_update_avg_price(self, seeded_client):
        """평균가 수정."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"avg_price": 200.0})
        assert r.status_code == 200
        assert r.json()["updated"]["avg_price"] == 200.0

    def test_update_multiple_fields(self, seeded_client):
        """여러 필드 동시 수정."""
        r = seeded_client.put(
            "/api/portfolio/sample/AAPL",
            json={
                "quantity": 15,
                "avg_price": 190.0,
                "sector": "BigTech",
            },
        )
        assert r.status_code == 200
        updated = r.json()["updated"]
        assert updated["quantity"] == 15
        assert updated["avg_price"] == 190.0
        assert updated["sector"] == "BigTech"

    def test_update_nonexistent(self, client):
        """존재하지 않는 종목 수정 → 404."""
        r = client.put("/api/portfolio/test/XXXX", json={"quantity": 5})
        assert r.status_code == 404

    def test_update_empty_body(self, seeded_client):
        """변경 필드 없으면 → 400."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={})
        assert r.status_code == 400

    def test_update_invalid_account(self, seeded_client):
        """유효하지 않은 계좌 → 400."""
        r = seeded_client.put("/api/portfolio/fake/AAPL", json={"quantity": 5})
        assert r.status_code == 400

    def test_update_invalid_quantity(self, seeded_client):
        """음수 수량 → 422."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"quantity": -1})
        assert r.status_code == 422


class TestPutValidation:
    """PUT 엔드포인트 경계값 검증."""

    def test_update_quantity_over_max(self, seeded_client):
        """수량 100,000 초과 → 422."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"quantity": 100_001})
        assert r.status_code == 422

    def test_update_avg_price_zero(self, seeded_client):
        """평균가 0 → 422."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"avg_price": 0})
        assert r.status_code == 422

    def test_update_avg_price_over_max(self, seeded_client):
        """평균가 10,000,000 초과 → 422."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"avg_price": 10_000_001})
        assert r.status_code == 422

    def test_update_sector_too_long(self, seeded_client):
        """섹터 50자 초과 → 422."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"sector": "A" * 51})
        assert r.status_code == 422

    def test_update_currency(self, seeded_client):
        """통화 변경."""
        r = seeded_client.put("/api/portfolio/sample/AAPL", json={"currency": "KRW"})
        assert r.status_code == 200
        assert r.json()["updated"]["currency"] == "KRW"

    def test_update_invalid_ticker_format(self, seeded_client):
        """유효하지 않은 ticker 포맷 → 400."""
        r = seeded_client.put("/api/portfolio/sample/invalid!", json={"quantity": 5})
        assert r.status_code == 400


class TestSyncErrorHandling:
    """YAML 동기화 실패 시 DB 변경 유지 확인."""

    def test_sync_failure_does_not_block_api(self, tmp_path, monkeypatch):
        """sync 실패해도 POST는 200 반환."""
        sync_db = tmp_path / "test.db"
        init_db(sync_db)

        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", sync_db)

        import nuri.core.portfolio_sync as sync_mod

        monkeypatch.setattr(sync_mod, "CONFIG_PATH", Path("/dev/null/impossible/path.yaml"))

        from nuri.api.main import app

        c = TestClient(app)

        r = c.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "MSFT",
                "quantity": 5,
                "avg_price": 400.0,
            },
        )
        assert r.status_code == 200

        r2 = c.get("/api/portfolio")
        assert r2.json()["count"] == 1


class TestPostValidation:
    """POST 엔드포인트 HoldingInput 검증 — 경계값."""

    def test_post_invalid_ticker(self, client):
        """잘못된 ticker 포맷 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "invalid!",
                "quantity": 10,
                "avg_price": 100.0,
            },
        )
        assert r.status_code == 422

    def test_post_quantity_zero(self, client):
        """수량 0 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 0,
                "avg_price": 100.0,
            },
        )
        assert r.status_code == 422

    def test_post_quantity_over_max(self, client):
        """수량 100,000 초과 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 100_001,
                "avg_price": 100.0,
            },
        )
        assert r.status_code == 422

    def test_post_avg_price_zero(self, client):
        """평균가 0 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 0,
            },
        )
        assert r.status_code == 422

    def test_post_avg_price_over_max(self, client):
        """평균가 10,000,000 초과 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 10_000_001,
            },
        )
        assert r.status_code == 422

    def test_post_invalid_account(self, client):
        """유효하지 않은 계좌 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "fake",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 100.0,
            },
        )
        assert r.status_code == 422

    def test_post_sector_too_long(self, client):
        """섹터 50자 초과 → 422."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 100.0,
                "sector": "A" * 51,
            },
        )
        assert r.status_code == 422


class TestDeleteValidation:
    """DELETE 엔드포인트 경로 파라미터 검증."""

    def test_delete_invalid_ticker_format(self, client):
        """유효하지 않은 ticker 포맷 → 400."""
        r = client.delete("/api/portfolio/sample/invalid!")
        assert r.status_code == 400


class TestYamlSync:
    def test_post_syncs_yaml(self, client, tmp_path):
        """POST 후 YAML 파일 생성 확인."""
        client.post(
            "/api/portfolio",
            json={
                "account": "test",
                "ticker": "NVDA",
                "quantity": 10,
                "avg_price": 130.0,
                "currency": "USD",
                "sector": "Semiconductor",
            },
        )
        yaml_path = tmp_path / "portfolio.yaml"
        assert yaml_path.exists()
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        holdings = data["accounts"]["test"]["holdings"]
        assert len(holdings) == 1
        assert holdings[0]["ticker"] == "NVDA"

    def test_put_syncs_yaml(self, seeded_client, tmp_path):
        """PUT 후 YAML에 변경 반영."""
        seeded_client.put("/api/portfolio/sample/AAPL", json={"quantity": 25})
        yaml_path = tmp_path / "portfolio.yaml"
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        holdings = data["accounts"]["sample"]["holdings"]
        assert holdings[0]["qty"] == 25

    def test_delete_syncs_yaml(self, seeded_client, tmp_path):
        """DELETE 후 YAML에서 제거."""
        seeded_client.delete("/api/portfolio/sample/AAPL")
        yaml_path = tmp_path / "portfolio.yaml"
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        sample = data["accounts"].get("sample", {})
        assert "holdings" not in sample or len(sample.get("holdings", [])) == 0

    def test_load_yaml_default_path(self, tmp_path, monkeypatch):
        """_load_yaml()를 인수 없이 호출 시 CONFIG_PATH 사용."""
        import nuri.core.portfolio_sync as sync_mod
        from nuri.core.portfolio_sync import _load_yaml

        nonexistent = tmp_path / "nonexistent.yaml"
        monkeypatch.setattr(sync_mod, "CONFIG_PATH", nonexistent)
        result = _load_yaml()
        assert result == {}

    def test_preserves_metadata(self, tmp_path, monkeypatch):
        """기존 YAML 메타데이터 (name, broker 등) 보존."""
        from nuri.core.portfolio_sync import sync_portfolio_to_yaml

        yaml_db = tmp_path / "test2.db"
        init_db(yaml_db)

        yaml_path = tmp_path / "portfolio.yaml"
        existing = {
            "accounts": {
                "test": {
                    "name": "Brokerage Alpha Cash Account",
                    "broker": "Brokerage Alpha Securities",
                    "currency": "USD",
                    "total_invested": 1000000,
                    "holdings": [],
                },
            },
        }
        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump(existing, f, allow_unicode=True)

        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 10,
                    "avg_price": 300.0,
                    "currency": "USD",
                    "sector": "SectorA",
                }
            ],
            db_path=yaml_db,
        )

        sync_portfolio_to_yaml(config_path=yaml_path, db_path=yaml_db)

        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        kp = data["accounts"]["test"]
        assert kp["name"] == "Brokerage Alpha Cash Account"
        assert kp["broker"] == "Brokerage Alpha Securities"
        assert kp["total_invested"] == 1000000
        assert len(kp["holdings"]) == 1
        assert kp["holdings"][0]["ticker"] == "TSLA"


class TestImport:
    """POST /api/portfolio/import tests."""

    def test_import_csv(self, client):
        """정상 CSV import."""
        csv_content = "account,ticker,quantity,avg_price,currency,sector\nsample,AAPL,10,180.0,USD,Tech\ntest,NVDA,5,130.0,USD,Semiconductor\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["imported"] == 2
        assert data["errors"] == []

        r2 = client.get("/api/portfolio")
        assert r2.json()["count"] == 2

    def test_import_minimal_columns(self, client):
        """필수 컬럼만 있는 CSV — currency/sector 기본값."""
        csv_content = "account,ticker,quantity,avg_price\nsample,MSFT,3,400.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 200
        assert r.json()["imported"] == 1

    def test_import_missing_required_column(self, client):
        """필수 컬럼 누락 → 400."""
        csv_content = "account,ticker,quantity\nsample,AAPL,10\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400
        assert "avg_price" in r.json()["detail"]

    def test_import_not_csv(self, client):
        """CSV가 아닌 파일 → 400."""
        r = client.post("/api/portfolio/import", files={"file": ("data.txt", b"hello", "text/plain")})
        assert r.status_code == 400
        assert "CSV" in r.json()["detail"]

    def test_import_empty_header(self, client):
        """빈 CSV → 400."""
        r = client.post("/api/portfolio/import", files=_csv_file(""))
        assert r.status_code == 400

    def test_import_invalid_ticker(self, client):
        """유효하지 않은 ticker → errors에 포함."""
        csv_content = "account,ticker,quantity,avg_price\nsample,invalid!,10,100.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400
        assert "ticker" in r.json()["detail"]

    def test_import_invalid_account(self, client):
        """유효하지 않은 계좌 → errors에 포함."""
        csv_content = "account,ticker,quantity,avg_price\nfake,AAPL,10,100.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400

    def test_import_invalid_number(self, client):
        """숫자 변환 실패 → errors에 포함."""
        csv_content = "account,ticker,quantity,avg_price\nsample,AAPL,abc,100.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400

    def test_import_zero_quantity(self, client):
        """quantity 0 → errors에 포함."""
        csv_content = "account,ticker,quantity,avg_price\nsample,AAPL,0,100.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400

    def test_import_partial_errors(self, client):
        """일부 행만 유효 → 유효한 행만 import, errors 반환."""
        csv_content = "account,ticker,quantity,avg_price\nsample,AAPL,10,180.0\nfake,BAD!,0,0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 200
        data = r.json()
        assert data["imported"] == 1
        assert len(data["errors"]) > 0

    def test_import_short_rows(self, client):
        csv_content = "account,ticker,quantity,avg_price,currency,sector\nsample,AAPL,10,180.0\nsample,MSFT,3\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))

        assert r.status_code == 200
        assert r.json()["imported"] == 1
        assert r.json()["errors"] == ["행 3: 빈 필드 avg_price"]
        assert client.get("/api/portfolio/export").text.splitlines()[1] == "sample,AAPL,10.0,180.0,USD,"

    def test_import_empty_field(self, client):
        """필수 필드가 비어있는 행 → errors."""
        csv_content = "account,ticker,quantity,avg_price\nsample,,10,100.0\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400

    def test_import_non_utf8(self, client):
        """비UTF-8 파일 → 400."""
        bad_bytes = b"\xc7\xd1\xb1\xdb"
        r = client.post("/api/portfolio/import", files={"file": ("test.csv", bad_bytes, "text/csv")})
        assert r.status_code == 400
        assert "UTF-8" in r.json()["detail"]

    def test_import_over_max_rows(self, client):
        """500행 초과 → 400."""
        header = "account,ticker,quantity,avg_price\n"
        rows = "".join(f"sample,T{i:04d},1,100.0\n" for i in range(501))
        r = client.post("/api/portfolio/import", files=_csv_file(header + rows))
        assert r.status_code == 400
        assert "500" in r.json()["detail"]

    def test_import_over_max_bytes(self, client, monkeypatch):
        """최대 업로드 바이트 초과 → 413."""
        import nuri.api.routes.portfolio as portfolio_mod

        assert portfolio_mod._MAX_IMPORT_BYTES == 2 * 1024 * 1024
        monkeypatch.setattr(portfolio_mod, "_MAX_IMPORT_BYTES", 64)
        csv_content = "account,ticker,quantity,avg_price\n" + ("sample,AAPL,10,180.0\n" * 5)
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 413

    @pytest.mark.parametrize(
        ("qty", "avg"),
        [
            ("nan", "100.0"),
            ("inf", "100.0"),
            ("-inf", "100.0"),
            ("10", "nan"),
            ("10", "inf"),
        ],
    )
    def test_import_rejects_non_finite_numbers(self, client, qty, avg):
        """nan/inf 수량·평균가는 검증을 통과하지 못하고 거부된다."""
        csv_content = f"account,ticker,quantity,avg_price\nsample,AAPL,{qty},{avg}\n"
        r = client.post("/api/portfolio/import", files=_csv_file(csv_content))
        assert r.status_code == 400
        assert client.get("/api/portfolio").json()["count"] == 0


class TestExport:
    """GET /api/portfolio/export tests."""

    def test_export_csv_empty(self, client):
        """빈 포트폴리오 CSV export."""
        r = client.get("/api/portfolio/export?format=csv")
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/csv; charset=utf-8"
        content = r.text
        assert "account" in content

    def test_export_csv_with_data(self, seeded_client):
        """데이터 있는 CSV export."""
        r = seeded_client.get("/api/portfolio/export?format=csv")
        assert r.status_code == 200
        lines = r.text.strip().split("\n")
        assert len(lines) == 2
        assert "AAPL" in lines[1]

    def test_export_yaml_with_data(self, seeded_client):
        """데이터 있는 YAML export."""
        r = seeded_client.get("/api/portfolio/export?format=yaml")
        assert r.status_code == 200
        assert "yaml" in r.headers["content-type"]
        data = yaml.safe_load(r.text)
        assert "accounts" in data
        assert "sample" in data["accounts"]
        holdings = data["accounts"]["sample"]["holdings"]
        assert len(holdings) == 1
        assert holdings[0]["ticker"] == "AAPL"

    def test_export_invalid_format(self, client):
        """지원하지 않는 format → 400."""
        r = client.get("/api/portfolio/export?format=json")
        assert r.status_code == 400

    def test_export_default_csv(self, client):
        """format 미지정 → CSV 기본값."""
        r = client.get("/api/portfolio/export")
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/csv; charset=utf-8"


class TestSamplePortfolio:
    """POST /api/portfolio/sample tests."""

    def test_load_sample(self, client):
        """샘플 포트폴리오 로드."""
        r = client.post("/api/portfolio/sample")
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert r.json()["loaded"] == 5

        r2 = client.get("/api/portfolio")
        assert r2.json()["count"] == 5

    def test_load_sample_replaces_existing(self, client):
        """샘플 재로드 시 기존 sample 계좌 교체."""
        client.post("/api/portfolio/sample")
        client.post("/api/portfolio/sample")
        r = client.get("/api/portfolio")
        assert r.json()["count"] == 5

    def test_load_sample_is_atomic_on_insert_failure(self, client, tmp_path):
        """샘플 삽입 중 DB 오류 시 기존 sample 계좌가 롤백되어 보존된다."""
        # 기존 sample 계좌에 종목 1건 시드
        r_seed = client.post(
            "/api/portfolio",
            json={
                "account": "sample",
                "ticker": "MSFT",
                "quantity": 7,
                "avg_price": 350.0,
                "currency": "USD",
                "sector": "Tech",
            },
        )
        assert r_seed.status_code == 200

        # 샘플 삽입 도중 VOO 행에서 실패를 주입하는 SQLite 트리거
        with get_db(tmp_path / "test.db") as conn:
            conn.execute(
                """
                CREATE TRIGGER fail_sample_voo
                BEFORE INSERT ON portfolio
                WHEN NEW.account = 'sample' AND NEW.ticker = 'VOO'
                BEGIN
                    SELECT RAISE(ABORT, 'injected sample insert failure');
                END;
                """
            )

        with pytest.raises(Exception, match="injected sample insert failure"):
            client.post("/api/portfolio/sample")

        # 단일 트랜잭션 롤백으로 기존 MSFT 보유가 그대로 남아야 한다
        r_after = client.get("/api/portfolio")
        assert r_after.status_code == 200
        holdings = r_after.json()["holdings"]
        assert len(holdings) == 1
        assert holdings[0]["ticker"] == "MSFT"
        assert holdings[0]["quantity"] == 7


class TestMetadata:
    """metadata JSON column roundtrip tests."""

    def test_post_with_metadata(self, client):
        """POST 시 metadata 저장."""
        r = client.post(
            "/api/portfolio",
            json={
                "account": "test",
                "ticker": "BBB",
                "quantity": 96,
                "avg_price": 20.0,
                "sector": "SectorB",
                "metadata": {"flag": "SELL", "note": "레버리지 ETF 금지"},
            },
        )
        assert r.status_code == 200

    def test_put_with_metadata(self, client):
        """PUT으로 metadata 수정."""
        client.post(
            "/api/portfolio",
            json={
                "account": "test",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 190.0,
            },
        )
        r = client.put(
            "/api/portfolio/test/AAPL",
            json={
                "metadata": {"flag": "HOLD", "target": 220},
            },
        )
        assert r.status_code == 200

    def test_metadata_roundtrip_yaml(self, client, tmp_path):
        """POST → YAML 동기화 → metadata 필드 복원 확인."""
        client.post(
            "/api/portfolio",
            json={
                "account": "test",
                "ticker": "BBB",
                "quantity": 96,
                "avg_price": 20.0,
                "sector": "SectorB",
                "metadata": {"flag": "SELL"},
            },
        )
        yaml_path = tmp_path / "portfolio.yaml"
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        holdings = data["accounts"]["test"]["holdings"]
        tsll = [h for h in holdings if h["ticker"] == "BBB"][0]
        assert tsll["flag"] == "SELL"

    def test_metadata_in_import(self, tmp_path, monkeypatch):
        """import_portfolio.py가 YAML의 추가 필드를 metadata로 보존."""
        from nuri.core.db import query

        meta_db = tmp_path / "test.db"
        init_db(meta_db)

        yaml_path = tmp_path / "portfolio.yaml"
        yaml_content = {
            "accounts": {
                "test": {
                    # 실계좌 메타데이터 — 없으면 import 필터가 픽스처로 보고 건너뛴다.
                    "name": "Metadata fixture",
                    "currency": "USD",
                    "holdings": [
                        {"ticker": "BBB", "qty": 96, "avg": 20.0, "sector": "SectorB", "flag": "SELL"},
                    ],
                },
            },
        }
        with open(yaml_path, "w") as f:
            yaml.dump(yaml_content, f)

        import scripts.ops.import_portfolio as imp

        records = imp.load_holdings(config_path=yaml_path)
        upsert_portfolio(records, db_path=meta_db)

        rows = query("SELECT metadata FROM portfolio WHERE ticker='BBB'", db_path=meta_db)
        assert rows
        meta = json.loads(rows[0]["metadata"])
        assert meta["flag"] == "SELL"

    def test_metadata_invalid_json_ignored(self, tmp_path, monkeypatch):
        """DB에 잘못된 JSON이 있어도 에러 없이 무시."""
        from nuri.core.portfolio_sync import sync_portfolio_to_yaml

        bad_db = tmp_path / "test.db"
        init_db(bad_db)
        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "BAD",
                    "quantity": 1,
                    "avg_price": 100.0,
                    "currency": "USD",
                    "sector": "",
                    "metadata": "not-valid-json{",
                }
            ],
            db_path=bad_db,
        )

        yaml_path = tmp_path / "out.yaml"
        count = sync_portfolio_to_yaml(config_path=yaml_path, db_path=bad_db)
        assert count == 1
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        bad = data["accounts"]["test"]["holdings"][0]
        assert bad["ticker"] == "BAD"
        assert "flag" not in bad

    def test_metadata_full_roundtrip(self, tmp_path, monkeypatch):
        """YAML → import → DB → sync → YAML: flag 완전 보존."""
        from nuri.core.portfolio_sync import sync_portfolio_to_yaml

        rt_db = tmp_path / "test.db"
        init_db(rt_db)

        yaml_path = tmp_path / "portfolio.yaml"
        yaml_content = {
            "accounts": {
                "test": {
                    "name": "Brokerage Alpha",
                    "currency": "USD",
                    "holdings": [
                        {"ticker": "BBB", "qty": 96, "avg": 20.0, "sector": "SectorB", "flag": "SELL"},
                        {"ticker": "NVDA", "qty": 20, "avg": 100.0, "sector": "Semiconductor"},
                    ],
                },
            },
        }
        with open(yaml_path, "w") as f:
            yaml.dump(yaml_content, f, allow_unicode=True)

        import scripts.ops.import_portfolio as imp

        records = imp.load_holdings(config_path=yaml_path)
        upsert_portfolio(records, db_path=rt_db)

        sync_portfolio_to_yaml(config_path=yaml_path, db_path=rt_db)

        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        holdings = data["accounts"]["test"]["holdings"]
        tsll = [h for h in holdings if h["ticker"] == "BBB"][0]
        nvda = [h for h in holdings if h["ticker"] == "NVDA"][0]
        assert tsll["flag"] == "SELL"
        assert "flag" not in nvda
        assert data["accounts"]["test"]["name"] == "Brokerage Alpha"
