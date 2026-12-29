"""Publish complete, independently reconciled conviction filings for ticker detail."""

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import NamedTuple

from nuri.core.db import get_db


class Position(NamedTuple):
    cusip: str
    security_class: str
    unit: str
    option_side: str
    ticker: str
    quantity: int
    amount: int


@dataclass(frozen=True)
class VerifiedFiling:
    report_period: date
    accession: str
    filing_date: date
    sequence: int
    kind: str
    positions: tuple[Position, ...]
    entry_count: int
    total_value: int


def _validate(f: VerifiedFiling) -> None:
    if (f.report_period.month, f.report_period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
        raise ValueError("Invalid report period")
    if not f.accession.strip() or f.filing_date < f.report_period or type(f.sequence) is not int:
        raise ValueError("Invalid filing identity")
    if not f.positions or len(f.positions) != f.entry_count or sum(r.amount for r in f.positions) != f.total_value:
        raise ValueError("Incomplete information table")
    for row in f.positions:
        if (
            len(row.cusip.strip()) != 9
            or not row.security_class.strip()
            or row.unit not in ("SH", "PRN")
            or row.option_side not in ("", "Put", "Call")
            or not row.ticker.strip()
            or row.ticker != row.ticker.strip().upper()
            or type(row.quantity) is not int
            or type(row.amount) is not int
            or row.quantity <= 0
            or row.amount < 0
        ):
            raise ValueError("Unresolved 13F position")


def _weights(chain: list[VerifiedFiling]) -> dict[str, float | None]:
    totals: Counter[str] = Counter()
    tickers = {}
    securities = {}
    for index, f in enumerate(chain):
        expected = ("NEW HOLDINGS", "RESTATEMENT") if index else ("ORIGINAL",)
        if f.sequence != index or f.kind not in expected or (index and f.filing_date < chain[index - 1].filing_date):
            raise ValueError("Incomplete or unordered amendments")
        if f.kind == "RESTATEMENT":
            totals.clear()
        for row in f.positions:
            security = row[:4]
            if (
                tickers.setdefault(security, row.ticker) != row.ticker
                or securities.setdefault(row.ticker, security) != security
            ):
                raise ValueError("Ambiguous 13F mapping")
            totals[row.ticker] += row.amount
    denominator = sum(totals.values())
    return {t: round(v * 100 / denominator, 4) if denominator else None for t, v in totals.items()}


def store_verified_filings(investor: str, cik: str, filings: list[VerifiedFiling]) -> None:
    """Require original and every amendment for each supplied quarter, in any input order."""
    if not investor.strip() or not cik.isascii() or not cik.isdigit() or len(cik) != 10 or not filings:
        raise ValueError("Missing 13F identity")
    chains = defaultdict(list)
    sources = {}
    for f in filings:
        _validate(f)
        if f.accession in sources:
            if f != sources[f.accession]:
                raise ValueError("Conflicting accession")
            continue
        sources[f.accession] = f
        chains[f.report_period.isoformat()].append(f)
    weights = {p: _weights(sorted(chain, key=lambda f: f.sequence)) for p, chain in chains.items()}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = {}
        for old_cik, name, acc, period, digest in conn.execute(
            "SELECT cik, investor, accession, report_period, digest FROM superinvestor_reports WHERE cik=? OR investor=?",
            (cik, investor),
        ):
            if (old_cik, name) != (cik, investor):
                raise ValueError("Ambiguous investor")
            if period in weights and acc not in sources:
                raise ValueError("Missing prior filing")
            existing[acc] = digest
        for acc, f in sources.items():
            fields = (f.report_period.isoformat(), f.filing_date.isoformat(), f.sequence, f.kind)
            digest = hashlib.sha256(json.dumps([fields, f.positions]).encode()).hexdigest()
            if acc in existing:
                if existing[acc] != digest:
                    raise ValueError("Conflicting accession")
                continue
            conn.execute(
                "INSERT INTO superinvestor_reports VALUES(?,?,?,?,?,?,?,?)", (cik, acc, investor, *fields, digest)
            )
            conn.executemany(
                "INSERT INTO superinvestor_lines VALUES(?,?,?,?,?,?,?,?,?,?)",
                [(cik, acc, i, *r) for i, r in enumerate(f.positions, 1)],
            )
        for period, positions in weights.items():
            conn.execute("DELETE FROM superinvestor_weights WHERE cik=? AND report_period=?", (cik, period))
            conn.executemany(
                "INSERT INTO superinvestor_weights(cik, report_period, ticker, portfolio_pct) VALUES (?, ?, ?, ?)",
                [(cik, period, ticker, pct) for ticker, pct in positions.items()],
            )
