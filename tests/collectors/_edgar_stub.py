"""edgartools 10-K stub — 행 순서 · 기간을 지정한 작은 재무제표와, 그 행들이 공시한 XBRL 팩트.

`row(..., filed=False)` 는 edgartools 가 부문 값으로 합성해 넣은 합계처럼 표에만 있는 값이다.
"""

from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import MagicMock

import pandas as pd


class Period(NamedTuple):
    column: str
    start: str | None
    end: str


FY_END = "2025-12-31"
FY = Period("2025-12-31 (FY)", "2025-01-01", FY_END)
PRIOR_FY = Period("2024-12-31 (FY)", "2024-01-01", "2024-12-31")
Q4 = Period("2025-12-31 (Q4)", "2025-10-01", FY_END)
YEAR_END = Period(FY_END, None, FY_END)
PRIOR_YEAR_END = Period("2024-12-31", None, "2024-12-31")


def row(concept, *values, parent=None, dimension=False, filed=True):
    """재무제표 한 행. 값이 없으면 제목(abstract) 행. `values` 는 기간 순서와 같다."""
    return {"concept": concept, "values": values, "parent": parent, "dimension": dimension, "filed": filed}


def _table(rows, periods) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "concept": r["concept"],
                **dict(zip([p.column for p in periods], r["values"] or [None] * len(periods), strict=True)),
                "abstract": not r["values"],
                "dimension": r["dimension"],
                "is_breakdown": False,
                "parent_concept": r["parent"],
            }
            for r in rows
        ]
    )


def _facts(rows, periods) -> list[dict]:
    return [
        {
            "concept": r["concept"].replace("_", ":", 1),
            "numeric_value": value,
            "is_dimensioned": r["dimension"],
            "period_start": p.start,
            "period_end": p.end if p.start else None,
            "period_instant": None if p.start else p.end,
        }
        for r in rows
        if r["filed"]
        for p, value in zip(periods, r["values"], strict=False)
    ]


def make_filing(
    income=None,
    balance=None,
    notes=(),
    income_periods=(FY,),
    balance_periods=(YEAR_END,),
    *,
    form="10-K",
    filed="2026-02-15",
    period=FY_END,
    is_xbrl=True,
    has_statements=None,
):
    """연차 공시 한 건.

    제표에 행 목록 대신 예외를 주면 조회 시 그 예외가 난다. `notes` 는 본문 표에 없는 연간 팩트 행.
    제표를 주면 부채·자본 총계 팩트가 딸린다. `has_statements=False` 는 수치 없이 제표 틀만 있는 수정 공시.
    """
    facts = _facts([row("dei_EntityPublicFloat", 5.0), *notes], (FY,))
    if has_statements is None:
        has_statements = income is not None or balance is not None
    if has_statements:
        facts += _facts([row("us-gaap_LiabilitiesAndStockholdersEquity", 1.0)], (YEAR_END,))
    statements = {}
    for name, rows, periods in (
        ("income_statement", income, income_periods),
        ("balance_sheet", balance, balance_periods),
    ):
        if isinstance(rows, list):
            facts += _facts(rows, periods)
            table = _table(rows, periods)
            statements[name] = MagicMock(to_dataframe=MagicMock(return_value=table))
        else:
            statements[name] = rows and MagicMock(to_dataframe=MagicMock(side_effect=rows))

    columns = ["concept", "numeric_value", "is_dimensioned", "period_start", "period_end", "period_instant"]
    fact_table = pd.DataFrame(facts, columns=columns)
    query = SimpleNamespace(to_dataframe=lambda: fact_table)
    financials = SimpleNamespace(
        xb=SimpleNamespace(facts=SimpleNamespace(query=lambda: query)),
        income_statement=lambda: statements["income_statement"],
        balance_sheet=lambda: statements["balance_sheet"],
    )
    report = SimpleNamespace(financials=financials, **statements)
    return SimpleNamespace(
        form=form,
        filing_date=filed,
        report_date=period,
        period_of_report=period,
        is_xbrl=is_xbrl,
        obj=MagicMock(return_value=report),
    )


def make_company(*filings, **statements):
    """`filings` 를 SEC 목록 순서대로 가진 `Company` stub. 없으면 `statements` 로 만든 10-K 한 건."""
    return MagicMock(get_filings=MagicMock(return_value=list(filings) or [make_filing(**statements)]))
