"""Publish complete, independently reconciled conviction filings for ticker detail."""

import hashlib
import json
import re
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
    source_sha256: str | None = None


def _validate(f: VerifiedFiling) -> None:
    if (f.report_period.month, f.report_period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}:
        raise ValueError("Invalid report period")
    if f.source_sha256 is not None and not re.fullmatch("[0-9a-f]{64}", f.source_sha256):
        raise ValueError("Invalid source fingerprint")
    if type(f.entry_count) is not int or type(f.total_value) is not int:
        raise ValueError("Invalid cover totals")
    if (
        not f.accession
        or f.accession.strip() != f.accession
        or f.filing_date < f.report_period
        or type(f.sequence) is not int
    ):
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


def _digest(fields, positions, source_sha256: str | None) -> str:
    # 기존 검증본의 지문 형식은 유지한다. 원문 연결 후에는 본문 변경도 충돌이다.
    payload = [fields, positions] if source_sha256 is None else [fields, positions, source_sha256]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def filing_digest(f: VerifiedFiling) -> str:
    fields = (f.report_period.isoformat(), f.filing_date.isoformat(), f.sequence, f.kind)
    return _digest(fields, f.positions, f.source_sha256)


def _prepare(investor: str, cik: str, filings: list[VerifiedFiling]):
    if (
        not investor.strip()
        or investor.strip() != investor
        or not cik.isascii()
        or not cik.isdigit()
        or len(cik) != 10
        or not filings
    ):
        raise ValueError("Missing 13F identity")
    chains = defaultdict(list)
    sources: dict[str, VerifiedFiling] = {}
    for f in filings:
        _validate(f)
        if f.accession in sources:
            if f != sources[f.accession]:
                raise ValueError("Conflicting accession")
            continue
        sources[f.accession] = f
        chains[f.report_period.isoformat()].append(f)
    for chain in chains.values():
        chain.sort(key=lambda f: f.sequence)
    return sources, {p: _weights(chain) for p, chain in chains.items()}


def _stored_lines(conn, cik, acc):
    lines = conn.execute(
        "SELECT ordinal,cusip,security_class,unit,option_side,ticker,quantity,amount "
        "FROM superinvestor_lines WHERE cik=? AND accession=? ORDER BY ordinal",
        (cik, acc),
    )
    return list(map(tuple, lines))


def _require_source_fingerprints(conn, cik, sources):
    if any(f.source_sha256 is None for f in sources.values()):
        raise ValueError("Missing source fingerprint")
    # 기관 전체가 대조 대상이다. 입력에서 빠진 분기도 저장된 행으로 구 지문 여부를 판별한다.
    for acc, period, day, seq, kind, digest in conn.execute(
        "SELECT accession, report_period, filing_date, sequence, kind, digest FROM superinvestor_reports WHERE cik=?",
        (cik,),
    ):
        if acc in sources:
            continue
        positions = [row[1:] for row in _stored_lines(conn, cik, acc)]
        if _digest((period, day, seq, kind), positions, None) == digest:
            raise ValueError("Missing source fingerprint")


def _check_existing(conn, investor, cik, sources, periods):
    existing = set()
    chains = defaultdict(list)
    for owner, name, acc, period, day, seq, kind, digest in conn.execute(
        "SELECT cik, investor, accession, report_period, filing_date, sequence, kind, digest FROM superinvestor_reports"
    ):
        if (owner == cik) != (name == investor):
            raise ValueError("Ambiguous investor")
        if acc not in sources:
            if owner == cik and period in periods:
                raise ValueError("Missing prior filing")
            continue
        f = sources[acc]
        if (
            owner != cik
            or acc in existing
            or (period, day, seq, kind, digest)
            != (f.report_period.isoformat(), f.filing_date.isoformat(), f.sequence, f.kind, filing_digest(f))
        ):
            raise ValueError("Conflicting accession")
        if _stored_lines(conn, cik, acc) != [(i, *r) for i, r in enumerate(f.positions, 1)]:
            raise ValueError("Stored lines differ")
        existing.add(acc)
        chains[period].append(f)
    for period in periods:
        actual = conn.execute(
            "SELECT ticker,portfolio_pct FROM superinvestor_weights WHERE cik=? AND report_period=? ORDER BY ticker",
            (cik, period),
        )
        expected = _weights(sorted(chains[period], key=lambda f: f.sequence))
        if list(map(tuple, actual)) != sorted(expected.items()):
            raise ValueError("Stored weights differ")
    return existing


def store_verified_filings(
    investor: str, cik: str, filings: list[VerifiedFiling], *, db_path=None, full_archive: bool = False
) -> int:
    """Return the count of new accessions determined under the write lock."""
    if full_archive and db_path is None:
        raise ValueError("Full archive requires an explicit database")
    sources, weights = _prepare(investor, cik, filings)
    with get_db(db_path=db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = _check_existing(conn, investor, cik, sources, weights)
        if not full_archive and existing == sources.keys():
            return 0
        _require_source_fingerprints(conn, cik, sources)
        if full_archive:
            count = conn.execute("SELECT COUNT(*) FROM superinvestor_reports WHERE cik=?", (cik,)).fetchone()[0]
            if len(sources) != len(filings) or len(existing) != count:
                raise ValueError("Archive coverage mismatch")
        changed = set()
        for acc, f in sources.items():
            if acc in existing:
                continue
            period = f.report_period.isoformat()
            changed.add(period)
            conn.execute(
                "INSERT INTO superinvestor_reports VALUES(?,?,?,?,?,?,?,?)",
                (cik, acc, investor, period, f.filing_date.isoformat(), f.sequence, f.kind, filing_digest(f)),
            )
            conn.executemany(
                "INSERT INTO superinvestor_lines VALUES(?,?,?,?,?,?,?,?,?,?)",
                [(cik, acc, i, *r) for i, r in enumerate(f.positions, 1)],
            )
        for period in changed:
            conn.execute("DELETE FROM superinvestor_weights WHERE cik=? AND report_period=?", (cik, period))
            conn.executemany(
                "INSERT INTO superinvestor_weights(cik, report_period, ticker, portfolio_pct) VALUES (?, ?, ?, ?)",
                [(cik, period, ticker, pct) for ticker, pct in weights[period].items()],
            )
        if full_archive:
            verify_filings(conn, investor, cik, filings)
        return len(sources) - len(existing)


def verify_filings(conn, investor: str, cik: str, filings: list[VerifiedFiling]) -> dict[str, int]:
    """Compare the complete archive for one manager to a restored snapshot."""
    sources, weights = _prepare(investor, cik, filings)
    existing = _check_existing(conn, investor, cik, sources, weights)
    counts = {
        "reports": len(sources),
        "lines": sum(f.entry_count for f in sources.values()),
        "weights": sum(map(len, weights.values())),
    }
    if existing != sources.keys() or len(sources) != len(filings):
        raise ValueError("Archive coverage mismatch")
    for table, count in counts.items():
        if conn.execute(f"SELECT COUNT(*) FROM superinvestor_{table} WHERE cik=?", (cik,)).fetchone()[0] != count:
            raise ValueError("Unexpected stored rows")
    return counts
