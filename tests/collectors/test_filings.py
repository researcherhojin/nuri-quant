"""Per-collector tests for filings.

Split from tests/test_collectors_all.py for module-level isolation.
"""

from unittest.mock import MagicMock, patch

import pytest

from tests.collectors._edgar_stub import FY, PRIOR_FY, PRIOR_YEAR_END, Q4, YEAR_END, make_company, make_filing, row


def _parse(*filings, **statements) -> dict | None:
    from nuri.collectors.filings import parse_10k

    with (
        patch("edgar.entity.Company", return_value=make_company(*filings, **statements)),
        patch("edgar.settings.set_identity"),
    ):
        return parse_10k("FAKE")


def _figures(**statements) -> dict:
    result = _parse(**statements) or {}
    return {k: v for k, v in result.items() if k not in {"ticker", "filing_date", "form"}}


class TestFigureSelection:
    """행 순서 · 기간에 휘둘리지 않고 최신 회계연도 연결 수치를 고른다. 확정 못 하면 키가 없다."""

    @pytest.mark.parametrize("parent_share", [970.0, -970.0], ids=["profit", "net_loss"])
    def test_noncontrolling_interest_before_net_income(self, parent_share):
        assert _figures(
            income=[
                row("us-gaap_ProfitLoss", parent_share + 30.0),
                row("us-gaap_NetIncomeLossAttributableToNoncontrollingInterest", 30.0),
                row("us-gaap_NetIncomeLoss", parent_share),
            ]
        ) == {"net_income": parent_share}

    def test_net_loss_without_parent_row_subtracts_noncontrolling_interest(self):
        """지배주주 귀속 행의 concept 이 NetIncomeLoss 가 아니면 ProfitLoss - 비귀속분."""
        assert _figures(
            income=[
                row("us-gaap_ProfitLoss", -800.0),
                row("us-gaap_NetIncomeLossAttributableToNoncontrollingInterest", 20.0),
                row("us-gaap_NetIncomeLossAvailableToCommonStockholdersBasic", -820.0),
            ]
        ) == {"net_income": -820.0}

    def test_abstract_heading_and_subtotal_before_total(self):
        assert _figures(
            income=[row("us-gaap_RevenuesAbstract"), row("us-gaap_Revenues", 1000.0)],
            balance=[
                row("us-gaap_AssetsAbstract"),
                row("us-gaap_AssetsCurrent", 300.0),
                row("us-gaap_Assets", 900.0),
                row("us-gaap_LiabilitiesAbstract"),
                row("us-gaap_LiabilitiesCurrent", 200.0),
                row("us-gaap_Liabilities", 600.0),
                row("us-gaap_LiabilitiesAndStockholdersEquity", 900.0),
            ],
        ) == {"revenue": 1000.0, "total_assets": 900.0, "total_liabilities": 600.0}

    def test_no_total_liabilities_row_stays_missing(self):
        assert _figures(
            balance=[
                row("us-gaap_Assets", 900.0),
                row("us-gaap_LiabilitiesAndStockholdersEquityAbstract"),
                row("us-gaap_LiabilitiesCurrent", 200.0),
                row("us-gaap_LiabilitiesAndStockholdersEquity", 900.0),
            ]
        ) == {"total_assets": 900.0}

    def test_prior_year_column_first(self):
        assert _figures(
            income=[row("us-gaap_Revenues", 700.0, 1000.0), row("us-gaap_OperatingIncomeLoss", 70.0, 100.0)],
            income_periods=(PRIOR_FY, FY),
            balance=[
                row("us-gaap_CashAndCashEquivalentsAtCarryingValue", 40.0, 50.0),
                row("us-gaap_Assets", 800.0, 900.0),
            ],
            balance_periods=(PRIOR_YEAR_END, YEAR_END),
        ) == {"revenue": 1000.0, "operating_income": 100.0, "total_assets": 900.0, "cash": 50.0}

    def test_fourth_quarter_column_before_the_year(self):
        assert _figures(income=[row("us-gaap_Revenues", 260.0, 1000.0)], income_periods=(Q4, FY)) == {"revenue": 1000.0}
        assert _figures(income=[row("us-gaap_Revenues", 260.0)], income_periods=(Q4,)) == {}

    def test_statement_for_another_year_stays_missing(self):
        assert (
            _figures(
                income=[row("us-gaap_Revenues", 700.0)],
                income_periods=(PRIOR_FY,),
                balance=[
                    row("us-gaap_CashAndCashEquivalentsAtCarryingValue", 40.0),
                    row("us-gaap_Assets", 800.0),
                ],
                balance_periods=(PRIOR_YEAR_END,),
            )
            == {}
        )

    def test_similar_concepts_are_not_figures(self):
        assert (
            _figures(
                income=[
                    row("us-gaap_CostOfRevenue", 600.0),
                    row("us-gaap_NetIncomeLossAttributableToNoncontrollingInterest", 30.0),
                    row("us-gaap_OtherOperatingIncome", 5.0),
                ],
                balance=[row("us-gaap_RestrictedCashAndCashEquivalentsAtCarryingValue", 5.0)],
            )
            == {}
        )

    def test_total_computed_from_segments_stays_missing(self):
        """edgartools 는 부문 값만 있는 행에 합계를 채워 넣는다 — 공시된 연결 수치가 아니다."""
        cash = "us-gaap_CashAndCashEquivalentsAtCarryingValue"
        assert _figures(balance=[row(cash, 50.0, filed=False), row(cash, 50.0, dimension=True)]) == {}

    def test_rounded_duplicate_fact_does_not_hide_the_figure(self):
        """주석이 같은 concept 을 반올림해 다시 태깅해도 본문 값을 쓴다."""
        revenue = "us-gaap_Revenues"
        face = [row(revenue, 1004.0), row(revenue, 1000.0, dimension=True)]
        assert _figures(income=face, notes=[row(revenue, 1000.0)]) == {"revenue": 1004.0}

    def test_bank_revenue_is_the_filed_total_not_a_fee_line(self):
        fees = "us-gaap_RevenueFromContractWithCustomerExcludingAssessedTax"
        face = [row(fees, 90.0), row("us-gaap_NoninterestIncome", 400.0)]
        assert _figures(income=face) == {}
        assert _figures(income=face, notes=[row("us-gaap_Revenues", float("nan"))]) == {}
        assert _figures(income=face, notes=[row("us-gaap_Revenues", 1000.0)]) == {"revenue": 1000.0}

    def test_broker_fee_line_above_net_interest_income_stays_missing(self):
        fees = "us-gaap_RevenueFromContractWithCustomerExcludingAssessedTax"
        assert _figures(income=[row(fees, 90.0), row("us-gaap_InterestIncomeExpenseNet", 600.0)]) == {}

    @pytest.mark.parametrize("parent", ["fake_TotalNetRevenues", None])
    def test_revenue_smaller_than_another_revenue_line_stays_missing(self, parent):
        component = row("us-gaap_Revenues", 400.0, parent=parent)
        total = row("fake_TotalNetRevenues", 1000.0)
        assert _figures(income=[component, total]) == {}
        assert _figures(income=[component, row("us-gaap_NoninterestIncome", 400.0), total]) == {}

    @pytest.mark.parametrize(
        "minority",
        [
            "us-gaap_NetIncomeLossAttributableToRedeemableNoncontrollingInterest",
            "fake_NetIncomeAttributableToMinorityInterest",
        ],
    )
    def test_net_income_with_other_minority_rows_stays_missing(self, minority):
        split = [row("us-gaap_ProfitLoss", 100.0), row(minority, 4.0)]
        assert _figures(income=split) == {}
        assert _figures(income=split[:1]) == {"net_income": 100.0}

    def test_component_of_custom_revenue_total_stays_missing(self):
        contract = "us-gaap_RevenueFromContractWithCustomerExcludingAssessedTax"
        custom_total = [row(contract, 400.0, parent="fake_TotalRevenues"), row("fake_TotalRevenues", 1000.0)]
        assert _figures(income=custom_total) == {}
        standard = [row("us-gaap_Revenues", 400.0, parent="fake_TotalRevenues"), row("fake_TotalRevenues", 1000.0)]
        assert _figures(income=standard) == {}
        assert _figures(income=[row(contract, 400.0), row("us-gaap_OperatingLeaseLeaseIncome", 600.0)]) == {}
        assert _figures(income=[row("us-gaap_PremiumsEarnedNet", 600.0), row(contract, 90.0)]) == {}
        assert _figures(
            income=[row(contract, 1000.0, parent="us-gaap_GrossProfit"), row("us-gaap_CostOfRevenue", 600.0)]
        ) == {"revenue": 1000.0}

    def test_segment_row_before_total(self):
        assert _figures(
            balance=[
                row("us-gaap_CashAndCashEquivalentsAtCarryingValue", 10.0, dimension=True),
                row("us-gaap_CashAndCashEquivalentsAtCarryingValue", 50.0),
            ]
        ) == {"cash": 50.0}

    def test_missing_figure_is_not_logged_as_zero(self, caplog):
        from nuri.collectors.filings import collect_filings

        fake = {"ticker": "FAKE", "filing_date": "2026-02-15", "form": "10-K", "revenue": 2e9}
        with patch("nuri.collectors.filings.parse_10k", return_value=fake), caplog.at_level("INFO"):
            collect_filings(tickers=["FAKE"])
        assert "Rev $2.0B, NI —" in caplog.text


def _original(revenue=1000.0, **kwargs):
    return make_filing(income=[row("us-gaap_Revenues", revenue)], **kwargs)


def _amendment(**kwargs):
    return make_filing(form="10-K/A", **{"filed": "2026-04-30", **kwargs})


class TestFilingSelection:
    """재무제표가 있는 최신 연차 공시를 고른다. "없음" 은 10-K 가 정말 없을 때뿐이다 (#2272)."""

    @pytest.mark.parametrize(
        "amendment",
        [
            _amendment(),
            _amendment(is_xbrl=False),
            _amendment(income=[row("us-gaap_Revenues", 9.0, filed=False)], has_statements=False),
            _amendment(balance=[row("us-gaap_AccruedLiabilitiesTextBlock")], has_statements=False),
        ],
        ids=["cover_only", "no_xbrl", "statement_shell_without_values", "notes_table_as_balance_sheet"],
    )
    def test_amendment_without_statements_falls_back_to_the_original(self, amendment):
        result = _parse(amendment, _amendment(filed="2026-03-02"), _original())
        assert result is not None
        assert (result["filing_date"], result["revenue"]) == ("2026-02-15", 1000.0)

    def test_amendment_without_xbrl_data_object_falls_back(self):
        """is_xbrl 표시와 달리 XBRL 첨부가 없으면 edgartools 의 financials 가 None 이다."""
        amendment = _amendment()
        amendment.obj.return_value.financials = None
        assert (_parse(amendment, _original()) or {})["revenue"] == 1000.0

    def test_amendment_with_statements_is_used(self):
        restated = _amendment(income=[row("us-gaap_Revenues", 900.0)])
        result = _parse(restated, _original()) or {}
        assert (result["filing_date"], result["revenue"]) == ("2026-04-30", 900.0)

    def test_late_amendment_of_an_older_year_does_not_replace_the_latest_year(self):
        older = _amendment(income=[row("us-gaap_Revenues", 700.0)], income_periods=(PRIOR_FY,), period="2024-12-31")
        assert (_parse(older, _original()) or {})["revenue"] == 1000.0

    def test_statements_without_identifiable_figures_do_not_fall_back_to_an_older_year(self):
        latest = make_filing(income=[row("fake_CustomRevenue", 5.0)])
        older = _original(700.0, income_periods=(PRIOR_FY,), period="2024-12-31", filed="2025-02-15")
        assert _parse(latest, older) == {"ticker": "FAKE", "filing_date": "2026-02-15", "form": "10-K"}

    @pytest.mark.parametrize(
        "unreadable",
        [make_filing(is_xbrl=False), make_filing(income=[row("us-gaap_Revenues", 5.0)], has_statements=False)],
        ids=["no_xbrl", "no_balance_total"],
    )
    def test_unreadable_original_does_not_fall_back_to_an_older_year(self, unreadable):
        older = _original(700.0, income_periods=(PRIOR_FY,), period="2024-12-31", filed="2025-02-15")
        with pytest.raises(LookupError, match="재무제표"):
            _parse(_amendment(), unreadable, older)

    def test_failure_on_the_newest_filing_is_raised_not_hidden_by_an_older_one(self):
        broken = _amendment()
        broken.obj.side_effect = ConnectionError("SEC down")
        with pytest.raises(ConnectionError):
            _parse(broken, _original())

    def test_unreadable_statements_are_raised(self):
        with pytest.raises(RuntimeError, match="inc broken"):
            _parse(income=RuntimeError("inc broken"))

    def test_amendments_without_an_original_are_not_reported_as_none(self):
        with pytest.raises(LookupError, match="재무제표"):
            _parse(_amendment(), _amendment(filed="2026-03-02"))

    def test_year_with_only_amendments_does_not_fall_back_to_an_older_year(self):
        """최신 회계연도에 원본 없이 제표 없는 수정 공시만 있으면 전년도 수치로 대신하지 않고 실패한다."""
        older = _original(700.0, income_periods=(PRIOR_FY,), period="2024-12-31", filed="2025-02-15")
        with pytest.raises(LookupError, match="재무제표"):
            _parse(_amendment(), _amendment(filed="2026-03-02"), older)

    @pytest.mark.parametrize("undated", [None, ""])
    @pytest.mark.parametrize("make", [_amendment, _original], ids=["amendment_without_statements", "original"])
    def test_newer_filing_without_report_date_does_not_fall_back_to_an_older_year(self, make, undated):
        """회계기간이 빈 새 공시는 더 최신 연도일 수 있다. 조용히 건너뛰면 전년도 수치가 최신으로 나간다."""
        older = _original(700.0, income_periods=(PRIOR_FY,), period="2024-12-31", filed="2025-02-15")
        with pytest.raises(LookupError, match="회계연도"):
            _parse(make(period=undated), older)

    @pytest.mark.parametrize("undated", [None, ""])
    def test_no_report_date_at_all_is_a_failure(self, undated):
        with pytest.raises(LookupError, match="회계연도"):
            _parse(_amendment(period=undated), _original(period=undated))

    def test_filing_without_report_date_before_the_latest_year_end_is_ignored(self):
        undated = _original(700.0, period=None, filed="2025-02-15")
        assert (_parse(_original(), undated) or {})["revenue"] == 1000.0

    def test_earlier_amendment_of_the_same_year_is_used_before_the_original(self):
        restated = _amendment(filed="2026-03-02", income=[row("us-gaap_Revenues", 900.0)])
        result = _parse(_amendment(), restated, _original()) or {}
        assert (result["filing_date"], result["revenue"]) == ("2026-03-02", 900.0)

    def test_batch_reports_failure_apart_from_missing_and_continues(self, caplog):
        from nuri.collectors.filings import collect_filings

        def parse(ticker):
            if ticker == "FAIL":
                raise ConnectionError("SEC down")
            return None if ticker == "NONE" else {"ticker": ticker, "filing_date": "2026-02-15", "form": "10-K"}

        tickers = ["FAIL", "NONE", *(f"T{i}" for i in range(18))]
        with patch("nuri.collectors.filings.parse_10k", side_effect=parse), caplog.at_level("INFO"):
            assert len(collect_filings(tickers=tickers)) == 18
        assert "FAIL: 10-K 조회 실패 — SEC down" in caplog.text
        assert "✅ 18 파싱 / ❌ 1 미발견 / ⚠️ 1 실패 — 미발견: NONE · 실패: FAIL" in caplog.text

    def test_cli_reports_failure_not_none(self, capsys):
        from nuri.collectors.filings import main

        with patch("nuri.collectors.filings.parse_10k", side_effect=ConnectionError("SEC down")):
            assert main(["--ticker", "FAKE"]) == 1
        out = capsys.readouterr().out
        assert "FAKE: 10-K 조회 실패 — SEC down" in out
        assert "10-K 없음" not in out


class TestFilings:
    @pytest.mark.parametrize("use_portfolio", [True, False], ids=["portfolio", "explicit"])
    def test_collect_filings_skips_kr_tickers(self, use_portfolio):
        from nuri.collectors.filings import collect_filings

        tickers = ["000001.KS", "000002.KQ", " 000003.ks ", "\t000004.kQ\n", "FAKE"]
        with (
            patch("nuri.collectors.filings.get_tickers", return_value=tickers),
            patch("nuri.collectors.filings.parse_10k", return_value=None) as parse,
        ):
            assert collect_filings(None if use_portfolio else tickers) == []
        parse.assert_called_once_with("FAKE")

    @pytest.mark.parametrize("ticker", ["000001.KS", " 000002.kQ "])
    def test_cli_rejects_kr_ticker_without_edgar_lookup(self, ticker, capsys):
        from nuri.collectors.filings import main

        with (
            patch("edgar.entity.Company", return_value=make_company()) as company,
            patch("edgar.settings.set_identity"),
        ):
            assert main(["--ticker", ticker]) == 1
        company.assert_not_called()
        assert "한국 종목은 SEC 10-K 수집 대상이 아님" in capsys.readouterr().out

    def test_parse_10k_no_filings(self):
        mock_co = MagicMock()
        mock_co.get_filings.return_value = []
        with patch("edgar.entity.Company", return_value=mock_co), patch("edgar.settings.set_identity"):
            from nuri.collectors.filings import parse_10k

            result = parse_10k("AAPL")
        assert result is None

    def test_collect_filings_empty(self, rich_db):
        from nuri.collectors.filings import collect_filings

        with patch("nuri.collectors.filings.parse_10k", return_value=None):
            result = collect_filings(tickers=["AAPL"])
        assert isinstance(result, list)

    def test_collect_filings_with_data(self, rich_db):
        from nuri.collectors.filings import collect_filings

        mock_data = {
            "ticker": "AAPL",
            "filing_date": "2026-01-15",
            "revenue": 400e9,
            "net_income": 100e9,
            "total_assets": 350e9,
            "total_debt": 120e9,
        }
        with patch("nuri.collectors.filings.parse_10k", return_value=mock_data):
            result = collect_filings(tickers=["AAPL"])
        assert len(result) == 1


class TestFilingsDeep:
    def test_collect_filings_multiple(self):
        from nuri.collectors.filings import collect_filings

        mock_data = {"ticker": "AAPL", "filing_date": "2026-01-15", "revenue": 400e9, "net_income": 100e9}
        with patch("nuri.collectors.filings.parse_10k", return_value=mock_data):
            result = collect_filings(tickers=["AAPL", "NVDA"])
        assert len(result) == 2


# ##############################################################################
# Source: test_coverage_round9.py
# ##############################################################################


class TestFilingsSave:
    def test_save_filings(self, rich_db):
        from nuri.collectors.filings import collect_filings

        mock_data = {
            "ticker": "AAPL",
            "filing_date": "2026-01-15",
            "revenue": 400e9,
            "net_income": 100e9,
            "total_assets": 350e9,
            "total_debt": 120e9,
        }
        with patch("nuri.collectors.filings.parse_10k", return_value=mock_data):
            result = collect_filings(tickers=["AAPL"])
        assert len(result) == 1


# ##############################################################################
# Source: test_coverage_round13.py
# ##############################################################################


class TestFilingsRealLike:
    def test_collect_save_flow(self, rich_db):
        from nuri.collectors.filings import collect_filings

        with patch(
            "nuri.collectors.filings.parse_10k",
            return_value={
                "ticker": "AAPL",
                "filing_date": "2026-01-15",
                "revenue": 400e9,
                "net_income": 100e9,
            },
        ):
            result = collect_filings(tickers=["AAPL", "NVDA", "TSLA"])
        assert len(result) == 3


# ##############################################################################
# Source: test_coverage_round17.py
# ##############################################################################


class TestFilingsCollectorParse10K:
    def test_parse_10k_success(self):
        result = _parse(
            income=[row("us-gaap_Revenues", 1000.0), row("us-gaap_NetIncomeLoss", 250.0)],
            balance=[row("us-gaap_Assets", 4000.0)],
        )
        assert result == {
            "ticker": "FAKE",
            "filing_date": "2026-02-15",
            "form": "10-K",
            "revenue": 1000.0,
            "net_income": 250.0,
            "total_assets": 4000.0,
        }

    def test_parse_10k_no_filings(self):
        from nuri.collectors.filings import parse_10k

        mock_company = MagicMock()
        mock_company.get_filings.return_value = []
        with patch("edgar.settings.set_identity"):
            with patch("edgar.entity.Company", return_value=mock_company):
                result = parse_10k("FAKE")
        assert result is None

    def test_parse_10k_exception(self):
        from nuri.collectors.filings import parse_10k

        with patch("edgar.settings.set_identity"):
            with patch("edgar.entity.Company", side_effect=RuntimeError("network")):
                with pytest.raises(RuntimeError, match="network"):
                    parse_10k("FAIL")

    def test_parse_10k_income_exception(self):
        result = _parse(income=None, balance=[row("us-gaap_Assets", 4000.0)])
        assert result is not None
        assert result["total_assets"] == 4000.0

    def test_collect_filings_with_tickers(self):
        from nuri.collectors.filings import collect_filings

        fake_result = {"ticker": "AAPL", "filing_date": "2025-02-01", "form": "10-K", "revenue": 100e9}
        with patch("nuri.collectors.filings.parse_10k", return_value=fake_result):
            results = collect_filings(tickers=["AAPL"])
        assert len(results) == 1

    def test_collect_filings_skips_none(self):
        from nuri.collectors.filings import collect_filings

        with patch("nuri.collectors.filings.parse_10k", return_value=None):
            results = collect_filings(tickers=["FAKE"])
        assert results == []

    def test_print_filings_empty(self, capsys):
        from nuri.collectors.filings import print_filings

        print_filings([])
        out = capsys.readouterr().out
        assert "없음" in out

    def test_print_filings_with_data(self, capsys):
        from nuri.collectors.filings import print_filings

        data = [
            {
                "ticker": "AAPL",
                "filing_date": "2025-02-01",
                "revenue": 100e9,
                "net_income": 25e9,
                "total_assets": 400e9,
                "cash": 60e9,
            }
        ]
        print_filings(data)
        out = capsys.readouterr().out
        assert "AAPL" in out


class TestFilingsCollectorMoreParse10K:
    def test_parse_10k_no_filings(self, monkeypatch):
        from nuri.collectors.filings import parse_10k

        mock_company = MagicMock()
        mock_company.get_filings.return_value = []
        import sys

        edgar_mock = MagicMock(Company=lambda t: mock_company, set_identity=MagicMock())
        monkeypatch.setitem(sys.modules, "edgar.entity", edgar_mock)
        monkeypatch.setitem(sys.modules, "edgar.settings", edgar_mock)
        assert parse_10k("AAPL") is None

    def test_parse_10k_exception(self, monkeypatch):
        import sys

        from nuri.collectors.filings import parse_10k

        edgar_mock = MagicMock(Company=MagicMock(side_effect=Exception("EDGAR error")), set_identity=MagicMock())
        monkeypatch.setitem(sys.modules, "edgar.entity", edgar_mock)
        monkeypatch.setitem(sys.modules, "edgar.settings", edgar_mock)
        with pytest.raises(Exception, match="EDGAR error"):
            parse_10k("AAPL")

    def test_collect_filings(self, monkeypatch, db_with_portfolio):
        from nuri.collectors.filings import collect_filings

        monkeypatch.setattr(
            "nuri.collectors.filings.parse_10k",
            lambda ticker: {"ticker": ticker, "filing_date": "2025-02-15", "form": "10-K", "revenue": 100e9},
        )
        assert len(collect_filings(tickers=["AAPL", "NVDA"])) == 2

    def test_collect_filings_some_none(self, monkeypatch, db_with_portfolio):
        from nuri.collectors.filings import collect_filings

        def mock_parse(ticker):
            return (
                {"ticker": "AAPL", "filing_date": "2025-02-15", "form": "10-K", "revenue": 100e9}
                if ticker == "AAPL"
                else None
            )

        monkeypatch.setattr("nuri.collectors.filings.parse_10k", mock_parse)
        assert len(collect_filings(tickers=["AAPL", "NVDA"])) == 1

    def test_print_filings_empty(self, capsys):
        from nuri.collectors.filings import print_filings

        print_filings([])
        assert "10-K 데이터 없음" in capsys.readouterr().out

    def test_print_filings_with_data(self, capsys):
        from nuri.collectors.filings import print_filings

        print_filings(
            [
                {
                    "ticker": "AAPL",
                    "filing_date": "2025-02-15",
                    "revenue": 100e9,
                    "net_income": 20e9,
                    "total_assets": 400e9,
                    "cash": 50e9,
                }
            ]
        )
        assert "AAPL" in capsys.readouterr().out

    def test_print_filings_missing_fields(self, capsys):
        from nuri.collectors.filings import print_filings

        print_filings([{"ticker": "XYZ", "filing_date": "2025-01-01"}])
        assert "XYZ" in capsys.readouterr().out


class TestCollectFilingsDefaultTickers:
    def test_collect_filings_default(self, monkeypatch, db_with_portfolio):
        from nuri.collectors.filings import collect_filings

        def mock_parse(ticker):
            return (
                {"ticker": ticker, "filing_date": "2025-02-15", "form": "10-K", "revenue": 50e9}
                if not ticker.endswith(".KS")
                else None
            )

        monkeypatch.setattr("nuri.collectors.filings.parse_10k", mock_parse)
        results = collect_filings()
        assert all(not r["ticker"].endswith(".KS") for r in results)
