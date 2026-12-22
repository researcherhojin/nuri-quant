# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOptionalMemberAccess=false
"""
SEC 10-K/10-Q 핵심 지표 파서 — edgartools 기반.

(edgartools EntityFilings/EntityFiling stub 부재, pandas dict[Hashable]
indexing — runtime 정상.)

최신 10-K에서 매출, 순이익, 총자산, 부채, 현금을 추출.
US 대형주만 (SEC EDGAR CIK 필요).

사용법:
    python -m nuri.collectors.filings
    python -m nuri.collectors.filings --ticker AAPL
"""

import argparse
import logging
import re

import pandas as pd

from nuri.core.db import get_tickers

logger = logging.getLogger(__name__)

# SEC EDGAR identity
EDGAR_IDENTITY = "Nuri-Quant research@nuri-quant.dev"

# 매출 총액 concept — 앞의 것이 우선. 계약 매출은 총액의 구성 항목일 수 있어 따로 다룬다 (_revenue).
_REVENUE_TOTALS = (
    "us-gaap_Revenues",
    "us-gaap_RevenuesNetOfInterestExpense",
    "us-gaap_RegulatedAndUnregulatedOperatingRevenue",
)
_CONTRACT_REVENUE = "us-gaap_RevenueFromContractWithCustomer"
# 순이자수익 · 비이자수익 행이 있으면 금융사 손익계산서다
_FINANCIAL_CONCEPTS = {
    "us-gaap_NoninterestIncome",
    "us-gaap_InterestIncomeExpenseNet",
    "us-gaap_InterestAndDividendIncomeOperating",
}

# 이름이 정확히 일치할 때만 쓰는 지표. 제한성 현금 · 단기투자 합산 concept 은 cash 가 아니다.
_EXACT_CONCEPTS = {
    "operating_income": "us-gaap_OperatingIncomeLoss",
    "total_assets": "us-gaap_Assets",
    "total_liabilities": "us-gaap_Liabilities",
    "cash": "us-gaap_CashAndCashEquivalentsAtCarryingValue",
}


def _filed_annual_values(xbrl, period_end: str) -> dict[str, set[float]]:
    """공시된 연결(차원 없는) 팩트의 concept → 값들. 회계연도 말 시점 값과 1년(52/53주) 기간 값만."""
    facts = xbrl.facts.query().to_dataframe()
    days = (pd.to_datetime(facts["period_end"]) - pd.to_datetime(facts["period_start"])).dt.days
    facts = facts[
        ~facts["is_dimensioned"].astype(bool)
        & (facts["period_end"].fillna(facts["period_instant"]) == period_end)
        & (days.isna() | days.between(350, 380))
        & facts["numeric_value"].notna()
    ]
    return facts["numeric_value"].groupby(facts["concept"].str.replace(":", "_")).agg(set).to_dict()


def _face_values(statement, filed: dict[str, set[float]], period_end: str) -> dict[str, float]:
    """재무제표 본문의 concept → 값. 같은 값이 연결 팩트로 공시된 행만 — 제목 · 부문 · 분기 · 합성 행이 빠진다.

    edgartools 는 부문 값만 공시된 행의 합계를 만들어 넣으므로 표의 값만으로는 공시값인지 알 수 없다.
    """
    df = statement.to_dataframe(presentation=False)  # 표시용 부호 반전 없이 공시 원값
    # 상위 매출 합계에 더해지는 매출 행은 총매출이 아니다
    is_component = df["concept"].str.contains("Revenue") & df["parent_concept"].str.contains("Revenue|Sales", na=False)
    df = df[~is_component & ~df["dimension"].astype(bool)]
    return {
        str(concept): float(value)
        for col in df.columns
        if col.startswith(period_end)
        for concept, value in zip(df["concept"], df[col], strict=True)
        if value in filed.get(concept, ())
    }


def _revenue(face: dict[str, float], filed: dict[str, set[float]]) -> float | None:
    lines = [c for c in face if re.search("Revenue|Sales|Lease|Premium", c) and not re.search("Cost|Expense", c)]
    total = next((face[c] for c in _REVENUE_TOTALS if c in face), None)
    if total is None and _FINANCIAL_CONCEPTS & face.keys():
        # 은행 · 증권: 본문의 계약 매출은 수수료 등 일부라 공시 총액 팩트만 쓴다
        totals = filed.get("us-gaap_Revenues", set())
        total = next(iter(totals)) if len(totals) == 1 else None
    elif total is None and lines == [next(iter(face), "")] and lines[0].startswith(_CONTRACT_REVENUE):
        # 계약 매출은 손익계산서 첫 줄이고 다른 매출 행(리스 · 보험료 · 회사 고유)이 없을 때만 총매출이다
        total = face[lines[0]]
    # 본문의 다른 매출 행보다 작으면 구성 항목이지 총액이 아니다
    return total if total is not None and all(face[c] <= total for c in lines) else None


def _net_income(face: dict[str, float]) -> float | None:
    """지배주주 귀속 순이익. 귀속 행이 없으면 연결 순이익에서 비지배지분을 뺀다."""
    if "us-gaap_NetIncomeLoss" in face:
        return face["us-gaap_NetIncomeLoss"]
    minority = [c for c in face if re.search("noncontrolling|minority", c, re.I) and "BeforeIncomeTaxes" not in c]
    if "us-gaap_ProfitLoss" not in face or minority not in (
        [],
        ["us-gaap_NetIncomeLossAttributableToNoncontrollingInterest"],
    ):
        return None
    return face["us-gaap_ProfitLoss"] - sum(face[c] for c in minority)


def _extract_figures(financials, period_end: str, ticker: str) -> dict[str, float]:
    """최신 회계연도 연결 재무 지표. 확정할 수 없는 값은 키를 넣지 않는다 (NaN · 추정치 금지)."""
    filed = _filed_annual_values(financials.xb, period_end)
    faces: dict[str, dict[str, float]] = {"income_statement": {}, "balance_sheet": {}}
    for name in faces:
        try:
            faces[name] = _face_values(getattr(financials, name)(), filed, period_end)
        except Exception as e:
            logger.debug(f"{ticker} {name}: {e}")

    income = faces["income_statement"]
    figures = {"revenue": _revenue(income, filed), "net_income": _net_income(income)}
    figures |= {field: (income | faces["balance_sheet"]).get(concept) for field, concept in _EXACT_CONCEPTS.items()}
    return {field: value for field, value in figures.items() if value is not None}


def parse_10k(ticker: str) -> dict | None:
    """최신 10-K에서 핵심 재무 지표 추출."""
    from edgar.entity import Company
    from edgar.settings import set_identity

    set_identity(EDGAR_IDENTITY)

    try:
        company = Company(ticker)
        filings = company.get_filings(form="10-K")
        if not filings or len(filings) == 0:
            return None

        latest = filings[0]
        obj = latest.obj()
        filing_date = str(latest.filing_date)

        result: dict = {
            "ticker": ticker,
            "filing_date": filing_date,
            "form": "10-K",
        }

        result.update(_extract_figures(obj.financials, str(latest.period_of_report), ticker))

        if len(result) > 3:  # ticker + filing_date + form + 최소 1개 지표
            return result
        return None

    except Exception as e:
        logger.debug(f"{ticker}: 10-K 파싱 실패 — {e}")
        return None


def collect_filings(tickers: list[str] | None = None) -> list[dict]:
    """복수 종목의 10-K 파싱."""
    from tqdm import tqdm

    if tickers is None:
        tickers = [t for t in get_tickers() if not t.endswith(".KS")]  # US only

    results = []
    failed: list[str] = []
    iterator = tqdm(tickers, desc="  10-K filings", unit="tk", disable=len(tickers) < 20)
    for ticker in iterator:
        result = parse_10k(ticker)
        if result:
            results.append(result)
            if len(tickers) < 20:
                rev, ni = (f"${result[k] / 1e9:.1f}B" if k in result else "—" for k in ("revenue", "net_income"))
                logger.info(f"  {ticker}: Rev {rev}, NI {ni} ({result['filing_date']})")
        else:
            failed.append(ticker)

    if len(tickers) >= 20:
        sample = ", ".join(failed[:5]) + (f" 외 {len(failed) - 5}개" if len(failed) > 5 else "")
        logger.info(
            "📊 SEC 10-K: ✅ %d 파싱 / ❌ %d 미발견 (%.1f%%) — failed: %s",
            len(results),
            len(failed),
            len(results) / len(tickers) * 100,
            sample or "없음",
        )

    return results


def print_filings(results: list[dict]) -> None:
    if not results:
        print("10-K 데이터 없음")
        return

    print(f"\n{'=' * 75}")
    print(f"  SEC 10-K Filings — {len(results)} companies")
    print(f"{'=' * 75}")
    print(f"  {'Ticker':<8} {'Filing':>12} {'Revenue':>12} {'Net Income':>12} {'Assets':>12} {'Cash':>12}")
    print(f"  {'-' * 70}")

    for r in results:
        rev = f"${r.get('revenue', 0) / 1e9:.1f}B" if r.get("revenue") else "—"
        ni = f"${r.get('net_income', 0) / 1e9:.1f}B" if r.get("net_income") else "—"
        assets = f"${r.get('total_assets', 0) / 1e9:.1f}B" if r.get("total_assets") else "—"
        cash = f"${r.get('cash', 0) / 1e9:.1f}B" if r.get("cash") else "—"
        print(f"  {r['ticker']:<8} {r['filing_date']:>12} {rev:>12} {ni:>12} {assets:>12} {cash:>12}")
    print()


def main(argv: list[str] | None = None) -> int:
    """CLI: `--ticker T` 면 그 종목의 최신 10-K, 없으면 보유 전체 (#1642: runpy 없이 테스트할 수 있게 분리)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="SEC 10-K Parser")
    parser.add_argument("--ticker", help="특정 종목만")
    args = parser.parse_args(argv)

    if args.ticker:
        result = parse_10k(args.ticker)
        if result:
            print_filings([result])
        else:
            print(f"{args.ticker}: 10-K 없음")
    else:
        results = collect_filings()
        print_filings(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
