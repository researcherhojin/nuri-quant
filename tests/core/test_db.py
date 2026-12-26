"""nuri.core.db 모듈 테스트 — in-memory SQLite로 격리."""

import json

import pandas as pd
import pytest

from nuri.core.db import (
    get_connection,
    get_db,
    get_latest_price,
    get_schema_version,
    get_tickers,
    init_db,
    query,
    query_df,
    replace_portfolio_account,
    upsert_macro,
    upsert_portfolio,
    upsert_prices,
)


@pytest.fixture
def db_path(tmp_path):
    """임시 DB 경로 픽스처."""
    path = tmp_path / "test.db"
    init_db(path)
    return path


class TestInitDb:
    def test_creates_all_tables(self, db_path):
        """init_db()가 모든 테이블을 생성하는지 확인."""
        conn = get_connection(db_path)
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        conn.close()

        table_names = {t["name"] for t in tables}
        expected = {
            "prices",
            "portfolio",
            "macro",
            "ark",
            "signals",
            "events",
            "news",
            "factors",
            "backtests",
        }
        assert expected.issubset(table_names)

    def test_idempotent(self, db_path):
        """init_db()를 두 번 호출해도 에러 없이 동작."""
        init_db(db_path)
        init_db(db_path)

    def test_busy_timeout_set(self, db_path):
        """busy_timeout=5000 설정 확인."""
        conn = get_connection(db_path)
        result = conn.execute("PRAGMA busy_timeout").fetchone()
        conn.close()
        assert result[0] == 5000


class TestUpsertPrices:
    def test_insert_and_query(self, db_path):
        """주가 데이터 삽입 후 조회."""
        df = pd.DataFrame(
            [
                {
                    "ticker": "TSLA",
                    "date": "2026-03-24",
                    "open": 250.0,
                    "high": 260.0,
                    "low": 245.0,
                    "close": 255.0,
                    "volume": 1000000,
                    "adj_close": 255.0,
                }
            ]
        )
        count = upsert_prices(df, db_path)
        assert count == 1

        result = query("SELECT * FROM prices WHERE ticker='TSLA'", db_path=db_path)
        assert len(result) == 1
        assert result[0]["close"] == 255.0

    def _row(self, date, close, volume=1000000):
        return {
            "ticker": "TSLA",
            "date": date,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": volume,
            "adj_close": close,
        }

    def test_half_row_without_close_is_not_written(self, db_path):
        """#1480 — yfinance 미확정 세션(가격 NaN, volume 만)은 '데이터 없음' 이지 NULL 가격이 아니다."""
        df = pd.DataFrame([self._row("2026-08-27", 250.0), self._row("2026-08-28", float("nan"), volume=38500185)])
        assert upsert_prices(df, db_path) == 1
        rows = query("SELECT date, close FROM prices WHERE ticker='TSLA' ORDER BY date", db_path=db_path)
        assert [r["date"] for r in rows] == ["2026-08-27"]
        assert query("SELECT count(*) n FROM prices WHERE close IS NULL", db_path=db_path)[0]["n"] == 0

    def test_half_row_does_not_replace_a_good_row(self, db_path):
        """INSERT OR REPLACE 라 반쪽 행이 같은 (ticker, date) 의 정상 행을 NULL 로 덮을 수 있었다."""
        upsert_prices(pd.DataFrame([self._row("2026-08-28", 255.0)]), db_path)
        assert upsert_prices(pd.DataFrame([self._row("2026-08-28", None)]), db_path) == 0
        assert query("SELECT close FROM prices WHERE ticker='TSLA'", db_path=db_path)[0]["close"] == 255.0

    def test_all_half_rows_returns_zero_without_touching_db(self, db_path):
        assert upsert_prices(pd.DataFrame([self._row("2026-08-28", float("nan"))]), db_path) == 0
        assert query("SELECT count(*) n FROM prices", db_path=db_path)[0]["n"] == 0

    def test_upsert_idempotent(self, db_path):
        """같은 데이터 두 번 삽입 시 레코드 수 1 유지."""
        df = pd.DataFrame(
            [
                {
                    "ticker": "TSLA",
                    "date": "2026-03-24",
                    "open": 250.0,
                    "high": 260.0,
                    "low": 245.0,
                    "close": 255.0,
                    "volume": 1000000,
                    "adj_close": 255.0,
                }
            ]
        )
        upsert_prices(df, db_path)
        upsert_prices(df, db_path)

        result = query("SELECT COUNT(*) as cnt FROM prices", db_path=db_path)
        assert result[0]["cnt"] == 1

    def test_empty_dataframe(self, db_path):
        """빈 DataFrame은 0 반환."""
        assert upsert_prices(pd.DataFrame(), db_path) == 0


class TestUpsertPricesRejectsImpossibleRows:
    """불가능한 가격이 섞인 종목은 배치째 거부하고, 다른 종목은 그대로 쓴다 (합성 티커 TST_*)."""

    @staticmethod
    def _bar(ticker="TST_BAD", date="2026-08-03", **over):
        bar = {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 100, "adj_close": 10.0}
        return {"ticker": ticker, "date": date, **bar, **over}

    @staticmethod
    def _ops(db_path):
        return query(
            "SELECT payload_json, priority FROM discord_outbox WHERE channel='ops' ORDER BY id", db_path=db_path
        )

    @pytest.mark.parametrize(
        "over",
        [
            {"close": "bad"},
            {"high": "NaN"},
            {"close": -1.0},
            {"close": 0.0},
            {"open": -0.01},
            {"high": -5.0},
            {"low": -5.0},
            {"high": 9.0, "low": 11.0},
            {"high": 0.0},  # low 는 양수 — 0 이어도 high < low 다
            {"open": 0.0, "high": 0.0},
            {"close": float("inf")},
            {"close": float("-inf")},
            {"open": float("inf")},
            {"high": float("inf")},
            {"low": float("-inf")},
            {"close": None, "open": -1.0},  # 종가 없는 반쪽 행도 음수면 배치를 믿을 수 없다
        ],
    )
    def test_one_bad_row_rejects_the_whole_ticker_only(self, db_path, over):
        upsert_prices(pd.DataFrame([self._bar(close=10.5)]), db_path)
        batch = pd.DataFrame(
            [
                self._bar(close=9.5),  # 같은 배치의 정상 행 — 기존 10.5 를 덮으면 안 된다
                self._bar(date="2026-08-04", **over),
                self._bar(date="2026-08-05"),
                self._bar(ticker="TST_OK"),
            ],
            index=[0, 0, 1, 1],  # concat 프레임처럼 중복 인덱스
        )

        assert upsert_prices(batch, db_path) == 1

        rows = query("SELECT ticker, date, close FROM prices ORDER BY ticker, date", db_path=db_path)
        assert [(r["ticker"], r["date"], r["close"]) for r in rows] == [
            ("TST_BAD", "2026-08-03", 10.5),
            ("TST_OK", "2026-08-03", 10.0),
        ]

    @pytest.mark.parametrize(
        "over",
        [
            {"open": 0.0, "high": 0.0, "low": 0.0},  # KIS 해외 현재가 — last 만 온다
            {"low": 0.0},
            {"open": None, "high": None, "low": None},
            {"high": 9.98},  # close 가 high 를 반올림 수준으로 넘는 정상 공급자 행
        ],
    )
    def test_valid_incomplete_rows_are_kept(self, db_path, over):
        assert upsert_prices(pd.DataFrame([self._bar(**over)]), db_path) == 1
        assert self._ops(db_path) == []

    @pytest.mark.parametrize("missing", ["open", "high", "low", "close", "volume"])
    @pytest.mark.parametrize("nullable", [True, False])
    def test_missing_values_do_not_abort_the_batch(self, db_path, missing, nullable):
        """pd.NA 는 비교 결과도 NA 라 마스크를 깨뜨릴 수 있다 — 결측은 NULL 로 쓴다."""
        numeric = {k: "Float64" for k in ("open", "high", "low", "close", "adj_close")} | {"volume": "Int64"}
        df = pd.DataFrame(
            [
                {**self._bar(ticker="TST_NA"), missing: pd.NA},
                self._bar(ticker="TST_OK"),
                self._bar(ticker="TST_BAD", close=-1.0),
            ]
        ).astype(numeric if nullable else object)
        assert df[missing].isna().sum() == 1

        upsert_prices(df, db_path)

        rows = {r["ticker"]: r for r in query("SELECT * FROM prices", db_path=db_path)}
        # 종가가 없는 행은 쓰지 않고(#1480), 나머지 결측은 NULL 로 쓴다
        assert set(rows) == ({"TST_OK"} if missing == "close" else {"TST_OK", "TST_NA"})
        assert missing == "close" or rows["TST_NA"][missing] is None
        assert (rows["TST_OK"]["close"], rows["TST_OK"]["volume"]) == (10.0, 100)

    def test_rejection_is_logged_and_staged_once_a_day(self, db_path, caplog):
        df = pd.DataFrame([self._bar(close=-1.0), self._bar(ticker="TST_OK")])
        upsert_prices(df, db_path, source="yfinance")
        upsert_prices(df, db_path, source="yfinance")

        assert "TST_BAD 1일 (2026-08-03~2026-08-03)" in caplog.text and "source=yfinance" in caplog.text
        rows = self._ops(db_path)
        assert len(rows) == 1 and rows[0]["priority"] == "high"
        assert "TST_BAD 1일 (2026-08-03~2026-08-03)" in json.loads(rows[0]["payload_json"])["summary"]
        assert "TST_OK" not in rows[0]["payload_json"]

    def test_mass_rejection_is_one_bounded_card(self, db_path):
        rows = [
            self._bar(ticker=f"TST_{i}", date=f"2026-08-{d:02d}", close=-1.0) for i in range(7) for d in range(1, 8)
        ]
        assert upsert_prices(pd.DataFrame(rows), db_path) == 0

        (row,) = self._ops(db_path)
        summary = json.loads(row["payload_json"])["summary"]
        assert "7종목" in summary and "TST_0 7일 (2026-08-01~2026-08-07)" in summary and "외 2종목" in summary
        assert "TST_6" not in summary

    def test_alert_failure_does_not_block_valid_tickers(self, db_path, monkeypatch, caplog):
        def _boom(*_a, **_k):
            raise RuntimeError("outbox down")

        monkeypatch.setattr("nuri.core.db.market_data.stage_outbox", _boom)
        df = pd.DataFrame([self._bar(close=-1.0), self._bar(ticker="TST_OK")])

        assert upsert_prices(df, db_path) == 1
        assert "알림 stage 실패" in caplog.text


class TestUpsertPortfolio:
    def test_insert_holdings(self, db_path):
        """보유 종목 삽입."""
        records = [
            {
                "account": "test",
                "ticker": "TSLA",
                "quantity": 33.0,
                "avg_price": 200.0,
                "currency": "USD",
                "sector": "SectorA",
            },
            {
                "account": "sample",
                "ticker": "005930.KS",
                "quantity": 4.0,
                "avg_price": 200500,
                "currency": "KRW",
                "sector": "Semiconductor",
            },
        ]
        count = upsert_portfolio(records, db_path)
        assert count == 2

    def test_upsert_updates_existing(self, db_path):
        """같은 (account, ticker) 삽입 시 업데이트."""
        r1 = [
            {
                "account": "test",
                "ticker": "TSLA",
                "quantity": 10.0,
                "avg_price": 300.0,
                "currency": "USD",
                "sector": "SectorA",
            }
        ]
        r2 = [
            {
                "account": "test",
                "ticker": "TSLA",
                "quantity": 33.0,
                "avg_price": 200.0,
                "currency": "USD",
                "sector": "SectorA",
            }
        ]
        upsert_portfolio(r1, db_path)
        upsert_portfolio(r2, db_path)

        result = query("SELECT quantity FROM portfolio WHERE ticker='TSLA'", db_path=db_path)
        assert len(result) == 1
        assert result[0]["quantity"] == 33.0


class TestReplacePortfolioAccount:
    """yaml → DB sync용 stale 행 자동 삭제."""

    def _seed(self, db_path):
        """test 3종목 + sample 1종목 시드."""
        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 10.0,
                    "avg_price": 300.0,
                    "currency": "USD",
                    "sector": "SectorA",
                },
                {
                    "account": "test",
                    "ticker": "BBB",
                    "quantity": 96.0,
                    "avg_price": 20.0,
                    "currency": "USD",
                    "sector": "SectorB",
                },
                {
                    "account": "test",
                    "ticker": "CCC",
                    "quantity": 20.0,
                    "avg_price": 150.0,
                    "currency": "USD",
                    "sector": "SectorC",
                },
                {
                    "account": "sample",
                    "ticker": "005930.KS",
                    "quantity": 5.0,
                    "avg_price": 50000.0,
                    "currency": "KRW",
                    "sector": "Semiconductor",
                },
            ],
            db_path,
        )

    def test_removes_stale_tickers(self, db_path):
        """yaml에서 사라진 ticker가 DB에서도 삭제됨."""
        self._seed(db_path)

        # test에 TSLA만 남기고 sync (BBB, OKLO는 청산)
        new_records = [
            {
                "account": "test",
                "ticker": "TSLA",
                "quantity": 33.0,
                "avg_price": 200.0,
                "currency": "USD",
                "sector": "SectorA",
            },
        ]
        deleted, inserted = replace_portfolio_account("test", new_records, db_path)

        assert deleted == 3
        assert inserted == 1

        rows = query(
            "SELECT ticker FROM portfolio WHERE account='test' ORDER BY ticker",
            db_path=db_path,
        )
        assert [r["ticker"] for r in rows] == ["TSLA"]

    def test_quantity_updated_on_replace(self, db_path):
        """기존 ticker의 수량/가격이 새 값으로 갱신됨."""
        self._seed(db_path)

        replace_portfolio_account(
            "test",
            [
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 33.0,
                    "avg_price": 200.0,
                    "currency": "USD",
                    "sector": "SectorA",
                },
            ],
            db_path,
        )

        rows = query("SELECT quantity, avg_price FROM portfolio WHERE ticker='TSLA'", db_path=db_path)
        assert rows[0]["quantity"] == 33.0
        assert rows[0]["avg_price"] == 200.0

    def test_does_not_touch_other_accounts(self, db_path):
        """sample 계좌는 test sync에 영향 받지 않음."""
        self._seed(db_path)

        replace_portfolio_account("test", [], db_path)

        toss_rows = query("SELECT ticker FROM portfolio WHERE account='sample'", db_path=db_path)
        assert len(toss_rows) == 1
        assert toss_rows[0]["ticker"] == "005930.KS"

    def test_empty_records_clears_account(self, db_path):
        """빈 records → 해당 계좌의 모든 행 삭제 (전량 청산)."""
        self._seed(db_path)

        deleted, inserted = replace_portfolio_account("test", [], db_path)

        assert deleted == 3
        assert inserted == 0

        rows = query("SELECT * FROM portfolio WHERE account='test'", db_path=db_path)
        assert rows == []

    def test_account_mismatch_raises(self, db_path):
        """records의 account가 인자와 다르면 ValueError."""
        with pytest.raises(ValueError, match="account mismatch"):
            replace_portfolio_account(
                "test",
                [
                    {
                        "account": "sample",
                        "ticker": "AAPL",
                        "quantity": 1.0,
                        "avg_price": 200.0,
                        "currency": "USD",
                        "sector": "BigTech",
                    },
                ],
                db_path,
            )

    def test_new_account_no_existing_rows(self, db_path):
        """기존에 없던 계좌도 정상 INSERT (deleted=0)."""
        deleted, inserted = replace_portfolio_account(
            "demo",
            [
                {
                    "account": "demo",
                    "ticker": "AMZN",
                    "quantity": 2.0,
                    "avg_price": 200.0,
                    "currency": "USD",
                    "sector": "BigTech",
                },
            ],
            db_path,
        )

        assert deleted == 0
        assert inserted == 1

    def test_metadata_default_none(self, db_path):
        """metadata 필드 미지정 시 None으로 INSERT."""
        replace_portfolio_account(
            "test",
            [
                {
                    "account": "test",
                    "ticker": "AAPL",
                    "quantity": 1.0,
                    "avg_price": 200.0,
                    "currency": "USD",
                    "sector": "BigTech",
                },
            ],
            db_path,
        )
        rows = query("SELECT metadata FROM portfolio WHERE ticker='AAPL'", db_path=db_path)
        assert rows[0]["metadata"] is None


class TestGetTickers:
    def test_all_tickers(self, db_path):
        """전체 티커 목록 조회."""
        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 33.0,
                    "avg_price": 200.0,
                    "currency": "USD",
                    "sector": "SectorA",
                },
                {
                    "account": "sample",
                    "ticker": "005930.KS",
                    "quantity": 4.0,
                    "avg_price": 200500,
                    "currency": "KRW",
                    "sector": "Semiconductor",
                },
            ],
            db_path,
        )

        tickers = get_tickers(db_path=db_path)
        assert set(tickers) == {"TSLA", "005930.KS"}

    def test_filter_by_account(self, db_path):
        """계좌별 필터링."""
        upsert_portfolio(
            [
                {
                    "account": "test",
                    "ticker": "TSLA",
                    "quantity": 33.0,
                    "avg_price": 200.0,
                    "currency": "USD",
                    "sector": "SectorA",
                },
                {
                    "account": "sample",
                    "ticker": "005930.KS",
                    "quantity": 4.0,
                    "avg_price": 200500,
                    "currency": "KRW",
                    "sector": "Semiconductor",
                },
            ],
            db_path,
        )

        tickers = get_tickers(account="sample", db_path=db_path)
        assert tickers == ["005930.KS"]


class TestQueryDf:
    def test_returns_dataframe(self, db_path):
        """query_df가 DataFrame 반환."""
        upsert_macro(
            [
                {"indicator": "fear_greed", "date": "2026-03-24", "value": 45.0, "source": "CNN"},
            ],
            db_path,
        )

        df = query_df("SELECT * FROM macro", db_path=db_path)
        assert isinstance(df, pd.DataFrame)
        assert len(df) == 1
        assert df.iloc[0]["indicator"] == "fear_greed"


class TestGetLatestPrice:
    def test_returns_latest(self, db_path):
        """최신 가격 반환."""
        df = pd.DataFrame(
            [
                {
                    "ticker": "TSLA",
                    "date": "2026-03-23",
                    "open": 240.0,
                    "high": 250.0,
                    "low": 235.0,
                    "close": 245.0,
                    "volume": 900000,
                    "adj_close": 245.0,
                },
                {
                    "ticker": "TSLA",
                    "date": "2026-03-24",
                    "open": 250.0,
                    "high": 260.0,
                    "low": 245.0,
                    "close": 255.0,
                    "volume": 1000000,
                    "adj_close": 255.0,
                },
            ]
        )
        upsert_prices(df, db_path)

        latest = get_latest_price("TSLA", db_path)
        assert latest is not None
        assert latest["date"] == "2026-03-24"
        assert latest["close"] == 255.0

    def test_returns_none_for_unknown(self, db_path):
        """없는 종목은 None 반환."""
        assert get_latest_price("XXXXX", db_path) is None


class TestSchemaMigration:
    def test_schema_version_table_exists(self, db_path):
        """init_db() 후 schema_version 테이블 존재."""
        conn = get_connection(db_path)
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchall()
        conn.close()
        assert len(tables) == 1

    def test_get_schema_version_initial(self, db_path):
        """마이그레이션 적용 후 최신 버전 — MAX(version) 기준."""
        from nuri.core.db import _MIGRATIONS

        expected = max(v for v, _, _ in _MIGRATIONS)
        assert get_schema_version(db_path) == expected

    def test_idempotent_with_migrations(self, db_path):
        """init_db() 여러 번 호출해도 schema_version 중복 없음."""
        from nuri.core.db import _MIGRATIONS

        init_db(db_path)
        init_db(db_path)
        rows = query("SELECT COUNT(*) as c FROM schema_version", db_path=db_path)
        assert rows[0]["c"] == len(_MIGRATIONS)


class TestMigration66PurgesHalfPriceRows:
    """#1630 — #1480 이전에 쓰인 close NULL 반쪽 행은 마이그레이션이 지운다."""

    def test_half_rows_are_deleted_and_good_rows_survive(self, db_path):
        with get_db(db_path) as conn:
            conn.execute("INSERT INTO prices (ticker, date, close, volume) VALUES ('XLK', '2026-08-27', 100.0, 1)")
            conn.execute("INSERT INTO prices (ticker, date, close, volume) VALUES ('XLK', '2026-08-28', NULL, 1)")
            conn.execute("DELETE FROM schema_version WHERE version = 66")
        init_db(db_path)
        rows = query("SELECT date, close FROM prices WHERE ticker = 'XLK' ORDER BY date", db_path=db_path)
        assert rows == [{"date": "2026-08-27", "close": 100.0}]
        assert query("SELECT COUNT(*) n FROM prices WHERE close IS NULL", db_path=db_path)[0]["n"] == 0


class TestMigration67PurgesZeroOpenBars:
    """#1644 — pykrx 가 거래정지일에 준 시가 0·거래량 0 행(stock_kr 이 그대로 저장)은 마이그레이션이 지운다."""

    def test_zero_open_bars_are_deleted_and_real_bars_survive(self, db_path):
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES ('000001.KS', '2025-12-01', 0, 0, 0, 5000.0, 0)"
            )
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES ('000001.KS', '2025-12-15', 5100.0, 5200.0, 5000.0, 5150.0, 10)"
            )
            conn.execute("DELETE FROM schema_version WHERE version = 67")
        init_db(db_path)
        rows = query("SELECT date FROM prices WHERE ticker = '000001.KS' ORDER BY date", db_path=db_path)
        assert [r["date"] for r in rows] == ["2025-12-15"]

    def test_open_zero_with_volume_is_kept(self, db_path):
        """시가 필드가 없는 KIS 미국 첫 관측 행(거래량은 있음)은 거래정지 모양이 아니다 — 지우지 않는다."""
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES ('SPY', '2026-10-06', 0, 0, 0, 775.1, 12345)"
            )
            conn.execute("DELETE FROM schema_version WHERE version = 67")
        init_db(db_path)
        assert query("SELECT COUNT(*) n FROM prices WHERE ticker = 'SPY'", db_path=db_path)[0]["n"] == 1


class TestMigration23ShortHorizonOutcomes:
    """#468 — outcome_7d/14d/21d columns added to recommendations."""

    def test_columns_exist_after_init(self, db_path):
        """Migration 23 적용 후 outcome_{7,14,21}d 모두 존재."""
        cols = {row["name"] for row in query("PRAGMA table_info(recommendations)", db_path=db_path)}
        assert {"outcome_7d", "outcome_14d", "outcome_21d"} <= cols

    def test_columns_are_real_nullable(self, db_path):
        """REAL nullable — forward-only NULL 호환성 (기존 row 보존)."""
        info = {row["name"]: row for row in query("PRAGMA table_info(recommendations)", db_path=db_path)}
        for col in ("outcome_7d", "outcome_14d", "outcome_21d"):
            assert info[col]["type"] == "REAL"
            assert info[col]["notnull"] == 0  # nullable

    def test_idempotent_rerun(self, db_path):
        """init_db() 재호출 시 ALTER TABLE 중복 실행 안 됨 (schema_version gate)."""
        init_db(db_path)
        init_db(db_path)
        # 컬럼 한 번만 존재 (재실행 시 OperationalError 'duplicate column' 안 발생)
        cols = [row["name"] for row in query("PRAGMA table_info(recommendations)", db_path=db_path)]
        assert cols.count("outcome_7d") == 1
        assert cols.count("outcome_14d") == 1
        assert cols.count("outcome_21d") == 1

    def test_existing_rows_have_null_outcomes(self, db_path):
        """Forward-only: 기존 row insert 후 outcome_*d 모두 NULL (lossy retrofit 금지)."""
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO recommendations (date, ticker, action, confidence, regime, signals) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("2026-04-08", "AAPL", "BUY", 75.0, "bull_low_vol", "[]"),
            )
        rows = query("SELECT outcome_7d, outcome_14d, outcome_21d FROM recommendations", db_path=db_path)
        assert rows[0]["outcome_7d"] is None
        assert rows[0]["outcome_14d"] is None
        assert rows[0]["outcome_21d"] is None


class TestDbMaintenance:
    def test_dry_run_leaves_everything(self, db_path, monkeypatch):
        """dry-run 은 checkpoint·VACUUM 도 하지 않고 끝난다."""
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        from scripts.db.maintenance import run_maintenance

        run_maintenance(dry_run=True)
        assert query("SELECT COUNT(*) AS c FROM pipeline_events", db_path=db_path)[0]["c"] == 0

    def test_the_job_deletes_no_rows(self, db_path, monkeypatch):
        """유지보수는 행을 지우지 않는다 — 대상 테이블이 전부 append-only 계약이다 (#1786).

        pipeline_events 는 STRATEGY §2.4 의 append-only journal, strategy_memory 는 append-only
        learning memory 다. 예전 보존 정책(90일 · 365일)은 버그로 한 번도 커밋되지 않았는데,
        버그만 고쳤다면 이 계약을 처음으로 깼다. 오래된 행을 심고 실제 실행 뒤에도 남는지 본다.
        """
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)

        from nuri.core.db import get_db

        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO pipeline_events (step, event_type, timestamp) VALUES ('collect', 'step_completed', "
                "datetime('now', '-400 days'))"
            )
            conn.execute(
                "INSERT INTO strategy_memory (snapshot_date, signal_id, regime, period, trades, win_rate, "
                "profit_factor, avg_return) VALUES (date('now', '-400 days'), 'old', NULL, 'all_time', 1, 0.5, 1.0, 0.0)"
            )

        from scripts.db.maintenance import run_maintenance

        run_maintenance(dry_run=False)
        assert query("SELECT COUNT(*) AS c FROM pipeline_events", db_path=db_path)[0]["c"] == 1
        assert query("SELECT COUNT(*) AS c FROM strategy_memory", db_path=db_path)[0]["c"] == 1

    def test_scheduler_db_maintenance_runs(self, db_path, monkeypatch):
        """스케줄러 _run_db_maintenance가 정상 실행."""
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)
        from nuri.scheduler import _run_db_maintenance

        _run_db_maintenance()  # 빈 DB에서도 에러 없이 실행


class TestUpsertNewsDedupCount:
    """#351 regression lock-in — upsert_news 가 실제 신규 삽입 수 반환.

    이전 구현은 `len(records)` 를 반환하여 URL UNIQUE 로 IGNORE 된 row 도 카운트 포함
    → 로그 "뉴스 N 건 수집" 과 DB 실제 상태 불일치 (§2.4 Observability 위배).
    `cursor.rowcount` 는 INSERT OR IGNORE 에서 실제 inserted rows 만 반환.
    """

    def _make_record(self, url: str, title: str = "t") -> dict:
        return {
            "ticker": "AAPL",
            "date": "2026-04-17",
            "title": title,
            "url": url,
            "source": "test",
            "sentiment": None,
        }

    def test_returns_actual_insert_count_on_url_dedup(self, db_path):
        """중복 URL 포함 input → 반환값이 dedup 후 실제 insert 건수."""
        from nuri.core.db import upsert_news

        records = [
            self._make_record("http://ex.com/1", "t1"),
            self._make_record("http://ex.com/1", "t2"),  # dup URL (IGNORED)
            self._make_record("http://ex.com/2", "t3"),
        ]
        ret = upsert_news(records, db_path=db_path)
        actual = query("SELECT COUNT(*) AS c FROM news", db_path=db_path)[0]["c"]

        assert ret == 2, f"expected actual insert count (2), got {ret}"
        assert ret == actual, "return value must equal DB row count (§2.4)"

    def test_second_call_with_same_urls_returns_zero(self, db_path):
        """동일 URL 재전송 → 전부 IGNORE → 반환 0 (이전엔 len(records) 반환 버그)."""
        from nuri.core.db import upsert_news

        r1 = [self._make_record("http://ex.com/A", "first")]
        assert upsert_news(r1, db_path=db_path) == 1

        # 같은 URL 다시 전송
        r2 = [self._make_record("http://ex.com/A", "second"), self._make_record("http://ex.com/B", "new")]
        ret = upsert_news(r2, db_path=db_path)
        assert ret == 1, f"only /B is new, expected 1, got {ret}"
        # DB 에 총 2 건 (A 는 first 그대로, B 신규)
        actual = query("SELECT COUNT(*) AS c FROM news", db_path=db_path)[0]["c"]
        assert actual == 2

    def test_empty_returns_zero(self, db_path):
        """빈 input → 0 (기존 동작 유지 — len([]) == cursor.rowcount == 0)."""
        from nuri.core.db import upsert_news

        assert upsert_news([], db_path=db_path) == 0


class TestUpsertArk:
    def test_empty_records_do_not_open_the_database(self, tmp_path):
        """빈 입력의 반환값은 가드가 없어도 0 이라 반환값만으로는 가드를 잠그지 못한다 (2026-10-27 mutation 실측).
        가드의 실제 효과 — 커넥션을 열지 않는다 — 를 본다: 없는 경로에 DB 파일이 생기면 안 된다."""
        from nuri.core.db import upsert_ark

        target = tmp_path / "never" / "opened.db"
        assert upsert_ark([], db_path=target) == 0
        assert not target.exists()

    def test_records_are_written(self, db_path):
        from nuri.core.db import query, upsert_ark

        row = {
            "date": "2026-10-23",
            "ticker": "AAA",
            "direction": "Buy",
            "shares": 100.0,
            "weight": 1.5,
            "fund": "ARKK",
        }
        assert upsert_ark([row], db_path=db_path) == 1
        assert query("SELECT ticker, direction FROM ark", db_path=db_path) == [{"ticker": "AAA", "direction": "Buy"}]


@pytest.mark.parametrize("binary", [b"10.5", bytearray(b"10.5"), memoryview(b"10.5")])
def test_binary_price_never_reaches_storage(db_path, binary):
    bar = TestUpsertPricesRejectsImpossibleRows._bar
    upsert_prices(pd.DataFrame([bar(close=11)]), db_path)
    batch = pd.DataFrame([bar(close=binary), bar(ticker="TST_OK", close="10.5")])
    upsert_prices(batch, db_path)
    rows = query("SELECT close, typeof(close) AS kind FROM prices ORDER BY ticker", db_path=db_path)
    assert [(r["close"], r["kind"]) for r in rows] == [(11, "real"), (10.5, "real")]
