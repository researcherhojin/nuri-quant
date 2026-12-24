"""Toss holdings reconcile lock-tests — 심볼매핑 + diff + dry-run/apply 게이트.

Toss API(get_holdings) 는 mock. DB 는 tmp 격리. 실 broker/holdings 데이터 미사용
(synthetic KRX 코드만). 브로커 주문 write 없음(§7.1) — DB/yaml 로컬 write 만 검증.
"""

from functools import partial
from unittest.mock import MagicMock, call, patch

import pytest
from requests.exceptions import HTTPError, Timeout

from nuri.core.db import init_db, query, replace_portfolio_account, upsert_portfolio
from scripts.ops import reconcile_toss as R


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "test.db"
    init_db(db_path=p)
    return p


def _seed(db, account="toss"):
    replace_portfolio_account(
        account,
        [
            {
                "account": account,
                "ticker": "005930.KS",
                "quantity": 10.0,
                "avg_price": 70000.0,
                "currency": "KRW",
                "sector": None,
                "metadata": None,
            }
        ],
        db_path=db,
    )


# synthetic Toss holdings 응답 (실데이터 아님)
_HOLDINGS = [
    {"symbol": "005930", "quantity": 15, "averagePurchasePrice": 72000, "marketCountry": "KR", "currency": "KRW"},
    {"symbol": "000000", "quantity": 5, "averagePurchasePrice": 1000, "marketCountry": "KR", "currency": "KRW"},
    {
        "symbol": "ZZZZ",
        "quantity": 0,
        "averagePurchasePrice": 10,
        "marketCountry": "US",
        "currency": "USD",
    },  # 0주 → skip
    {"symbol": "ZZZZ", "quantity": 2, "marketCountry": "US", "currency": "USD"},
    {"symbol": "000001", "quantity": 0, "marketCountry": "KR"},
]
_STOCKS = {"result": [{"symbol": "005930", "market": "KOSPI"}, {"symbol": "000000", "market": "KOSDAQ"}]}


@pytest.fixture
def stock_lookup():
    with patch.object(R.toss, "_authed_get", return_value=_STOCKS) as lookup:
        yield lookup


class TestFetch:
    def test_maps_and_filters_zero_qty(self):
        response = MagicMock()
        response.json.return_value = _STOCKS
        with (
            patch.object(R.toss, "get_holdings", return_value=_HOLDINGS),
            patch.object(R.toss, "get_access_token", return_value="test"),
            patch("requests.get", return_value=response) as get,
        ):
            recs = R.fetch_toss_records()
        get.assert_called_once_with(
            f"{R.toss.TOSS_BASE}/api/v1/stocks",
            params={"symbols": "005930,000000"},
            headers={"Authorization": "Bearer test"},
            timeout=15,
        )
        tickers = {r["ticker"] for r in recs}
        assert tickers == {"005930.KS", "000000.KQ", "ZZZZ"}
        rec = next(r for r in recs if r["ticker"] == "005930.KS")
        assert rec["quantity"] == 15.0 and rec["avg_price"] == 72000.0 and rec["account"] == "toss"

    def test_non_kr_does_not_look_up_market(self, stock_lookup):
        with patch.object(R.toss, "get_holdings", return_value=[_HOLDINGS[3]]):
            assert [r["ticker"] for r in R.fetch_toss_records()] == ["ZZZZ"]
        stock_lookup.assert_not_called()

    def test_batches_stock_lookup_at_200_distinct_symbols(self, stock_lookup):
        symbols = [f"{i:06}" for i in range(201)]
        holdings = [{"symbol": symbol, "marketCountry": "KR", "quantity": 1} for symbol in symbols]
        stock_lookup.side_effect = [
            {"result": [{"symbol": symbol, "market": "KOSDAQ"} for symbol in batch]}
            for batch in (symbols[:200], symbols[200:])
        ]
        with patch.object(R.toss, "get_holdings", return_value=[*holdings, holdings[0]]):
            records = R.fetch_toss_records()
        assert records[-2]["ticker"] == f"{symbols[-1]}.KQ"
        assert stock_lookup.call_args_list == [
            call("/api/v1/stocks", {"symbols": ",".join(symbols[:200])}),
            call("/api/v1/stocks", {"symbols": symbols[-1]}),
        ]


class TestDiff:
    def test_added_removed_changed(self):
        current = {
            "005930.KS": {"quantity": 10.0, "avg_price": 70000.0},
            "111111.KS": {"quantity": 1.0, "avg_price": 100.0},
        }
        fetched = [
            {"ticker": "005930.KS", "quantity": 15.0, "avg_price": 72000.0},  # changed
            {"ticker": "222222.KS", "quantity": 2.0, "avg_price": 200.0},
        ]  # added
        d = R.compute_diff(current, fetched)
        assert d["added"] == ["222222.KS"]
        assert d["removed"] == ["111111.KS"]
        assert d["changed"] == ["005930.KS"]

    def test_no_change(self):
        current = {"005930.KS": {"quantity": 10.0, "avg_price": 70000.0}}
        fetched = [{"ticker": "005930.KS", "quantity": 10.0, "avg_price": 70000.0}]
        d = R.compute_diff(current, fetched)
        assert not (d["added"] or d["removed"] or d["changed"])


class TestReconcile:
    def test_dry_run_does_not_write_db(self, db, capsys, stock_lookup):
        _seed(db)  # 현재 005930.KS 10주
        with patch("nuri.collectors.toss.get_holdings", return_value=_HOLDINGS):
            res = R.reconcile(dry_run=True, db_path=db)
        # DB 미변경 — 여전히 10주
        rows = query("SELECT quantity FROM portfolio WHERE account='toss' AND ticker='005930.KS'", db_path=db)
        assert rows[0]["quantity"] == 10.0
        assert res["applied"] is False
        out = capsys.readouterr().out
        assert "DRY-RUN" in out and "dry-run" in out

    def test_apply_writes_db(self, db, stock_lookup):
        _seed(db)
        with (
            patch("nuri.collectors.toss.get_holdings", return_value=_HOLDINGS),
            patch("scripts.ops.reconcile_toss.sync_portfolio_to_yaml") as sync,
        ):
            res = R.reconcile(dry_run=False, db_path=db)
        rows = {
            r["ticker"]: r["quantity"]
            for r in query("SELECT ticker, quantity FROM portfolio WHERE account='toss'", db_path=db)
        }
        assert rows == {"005930.KS": 15.0, "000000.KQ": 5.0, "ZZZZ": 2.0}
        assert res["applied"] is True
        sync.assert_called_once()  # yaml 동기 호출됨

    def test_apply_rejects_malformed_http_200_without_writing(self, db, tmp_path, monkeypatch, capsys):
        _seed(db)
        config = tmp_path / "portfolio.yaml"
        R.sync_portfolio_to_yaml(config_path=config, db_path=db)
        db_before = query("SELECT * FROM portfolio", db_path=db)
        yaml_before = config.read_bytes()
        response = MagicMock(status_code=200)
        response.json.return_value = {"error": {"message": "response detail"}}
        monkeypatch.setenv("TOSS_ACCOUNT_SEQ", "test")

        with (
            patch.object(R.toss, "get_access_token", return_value="test"),
            patch("requests.get", return_value=response),
            patch.object(R, "reconcile", side_effect=partial(R.reconcile, db_path=db, config_path=config)),
            patch.object(R, "replace_portfolio_account", wraps=R.replace_portfolio_account) as replace,
            patch.object(R, "sync_portfolio_to_yaml", wraps=R.sync_portfolio_to_yaml) as sync,
        ):
            rc = R.main(["--apply"])

        assert (query("SELECT * FROM portfolio", db_path=db), config.read_bytes()) == (db_before, yaml_before)
        replace.assert_not_called()
        sync.assert_not_called()
        assert rc == 2
        err = capsys.readouterr().err
        assert "응답" in err
        assert "response detail" not in err

    @pytest.mark.parametrize(
        ("response", "error", "reason"),
        [
            (None, HTTPError("response detail"), "HTTPError"),
            (None, Timeout("response detail"), "Timeout"),
            (None, ValueError("response detail"), "ValueError"),
            (None, R.toss.TossCredentialsError("response detail"), "TossCredentialsError"),
            ({}, None, "응답 누락"),
            ([], None, "응답 누락"),
            ({"result": [None, {"symbol": "005930", "market": "KOSPI"}]}, None, "응답 누락"),
            ({"result": [{"symbol": "000000"}]}, None, "응답 누락"),
            ({"result": [{"symbol": "000001", "market": "KOSPI"}]}, None, "응답 누락"),
            ({"result": [{"symbol": "000000", "market": "KR_ETC"}]}, None, "KR_ETC"),
            ({"result": [{"symbol": "000000", "market": "UNKNOWN"}]}, None, "알 수 없는 market"),
            (
                {"result": [{"symbol": "000000", "market": "KOSPI"}, {"symbol": "000000", "market": "KOSDAQ"}]},
                None,
                "시장 조회 실패",
            ),
        ],
        ids=[
            "http",
            "timeout",
            "invalid-json",
            "auth",
            "missing-result",
            "invalid-body",
            "missing-symbol",
            "missing-market",
            "unexpected-symbol",
            "etc",
            "unknown",
            "conflicting-market",
        ],
    )
    def test_unresolved_market_blocks_apply(self, db, capsys, stock_lookup, response, error, reason):
        _seed(db)
        before = query("SELECT * FROM portfolio", db_path=db)
        stock_lookup.return_value = response
        stock_lookup.side_effect = error
        with (
            patch.object(R.toss, "get_holdings", return_value=_HOLDINGS),
            patch.object(R, "reconcile", side_effect=partial(R.reconcile, db_path=db)),
            patch.object(R, "replace_portfolio_account", wraps=replace_portfolio_account) as replace,
            patch.object(R, "sync_portfolio_to_yaml") as sync,
        ):
            rc = R.main(["--apply"])
        assert query("SELECT * FROM portfolio", db_path=db) == before
        replace.assert_not_called()
        sync.assert_not_called()
        assert rc != 0
        err = capsys.readouterr().err
        assert "--apply" in err and "000000" in err and reason in err
        assert "response detail" not in err

    def test_dry_run_reports_unresolved_market_without_diff(self, db, capsys, stock_lookup):
        stock_lookup.return_value = {
            "result": [{"symbol": "005930", "market": "KOSPI"}, {"symbol": "000000", "market": "KR_ETC"}]
        }
        with patch.object(R.toss, "get_holdings", return_value=_HOLDINGS):
            res = R.reconcile(db_path=db)
        assert res["applied"] is False
        assert res["diff"] is None
        out = capsys.readouterr().out
        assert "DRY-RUN" in out and "000000" in out and "KR_ETC" in out
        assert "  + " not in out and "  - " not in out

    def test_existing_kosdaq_no_diff_and_preserves_first_buy_date(self, db, stock_lookup):
        upsert_portfolio(
            [
                {
                    "account": "toss",
                    "ticker": "000000.KQ",
                    "quantity": 5,
                    "avg_price": 1000,
                    "currency": "KRW",
                    "sector": None,
                    "first_buy_date": "2000-01-01",
                }
            ],
            db_path=db,
        )
        with (
            patch.object(R.toss, "get_holdings", return_value=[_HOLDINGS[1]]),
            patch.object(R, "sync_portfolio_to_yaml") as sync,
        ):
            res = R.reconcile(dry_run=False, db_path=db)
        assert res["diff"] == {"added": [], "removed": [], "changed": []}
        assert query("SELECT ticker, first_buy_date FROM portfolio", db_path=db) == [
            {"ticker": "000000.KQ", "first_buy_date": "2000-01-01"}
        ]
        sync.assert_called_once()

    def test_main_creds_error_returns_2(self, capsys):
        err = R.toss.TossCredentialsError("no account")
        with patch("nuri.collectors.toss.get_holdings", side_effect=err):
            rc = R.main(["--apply"])
        assert rc == 2
        assert "오류" in capsys.readouterr().out

    def test_main_dry_run_default(self):
        # 기본(인자 없음) → reconcile(dry_run=True) 디스패치 (실 DB 미접근)
        with patch("scripts.ops.reconcile_toss.reconcile") as rec:
            rc = R.main([])
        assert rc == 0
        assert rec.call_args.kwargs["dry_run"] is True
