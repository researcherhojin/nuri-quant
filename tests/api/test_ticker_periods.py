from dataclasses import replace
from datetime import date

import pytest

from nuri.core.db import get_db
from nuri.core.superinvestor_reports import Position, VerifiedFiling, store_verified_filings

MARCH = date(2023, 3, 31)
JUNE = date(2023, 6, 30)
MAY = date(2023, 5, 15)
AUG = date(2023, 8, 14)
CIK = "0000000001"


def filing(period, acc, day, value, seq=0, kind="ORIGINAL", ticker="DEMO"):
    entries = (
        Position("000000001", "COM", "SH", "", ticker, 1, value),
        Position("000000002", "COM", "SH", "", "REST", 1, 100 - value),
        Position("000000003", "COM", "SH", "", "ZERO", 1, 0),
    )
    return VerifiedFiling(period, acc, day, seq, kind, entries, 3, 100, source_sha256="a" * 64)


def rows(client, ticker="DEMO"):
    response = client.get(f"/api/ticker/{ticker}?stored_only=true")
    assert response.status_code == 200
    return response.json()["superinvestors"]


def test_same_day_quarters(client):
    with get_db() as c:
        c.executemany(
            "INSERT INTO superinvestors(investor, filing_date, ticker, shares, market_value, portfolio_pct, investor_class) "
            "VALUES (?, ?, 'DEMO', 1, 1, ?, ?)",
            [
                ("Example", MAY.isoformat(), 4, "conviction"),
                ("Example", AUG.isoformat(), 5, "conviction"),
                ("Other", AUG.isoformat(), 0, "conviction"),
                ("Bank", AUG.isoformat(), 90, "dealer"),
            ],
        )
    old = rows(client)
    assert len(old) == 3 and all(r["report_period"] is None for r in old)
    reports = [
        filing(MARCH, "a", MAY, 6),
        filing(MARCH, "b", AUG, 8, 1, "NEW HOLDINGS"),
        filing(JUNE, "c", AUG, 7),
    ]
    for batch in (reports, reports[::-1]):
        store_verified_filings("Example", CIK, batch)
        quarters = [
            {"investor": "Example", "portfolio_pct": 7.0, "filing_date": "2023-08-14", "report_period": p}
            for p in ("2023-06-30", "2023-03-31")
        ]
        other = next(r for r in old if r["investor"] == "Other")
        assert rows(client) == [quarters[0], other, quarters[1]]
        assert [r["portfolio_pct"] for r in rows(client, "ZERO")] == [0, 0]
    with get_db() as c:
        assert c.execute("SELECT count(*) FROM superinvestors").fetchone()[0] == 4


def test_amendment_and_conflict(client):
    a = filing(MARCH, "a", MAY, 1)
    b = filing(MARCH, "b", AUG, 3, 1, "NEW HOLDINGS")
    store_verified_filings("Example", CIK, [a])
    assert rows(client)[0]["filing_date"] == "2023-05-15"
    store_verified_filings("Example", CIK, [b, a, b])
    before = rows(client)
    assert len(before) == 1 and before[0]["portfolio_pct"] == 2
    with pytest.raises(ValueError, match="Missing 13F identity"):
        store_verified_filings("Example", "", [a, b])
    with pytest.raises(ValueError, match="Ambiguous investor"):
        store_verified_filings("Another", CIK, [a, b])
    for bad in (
        [replace(a, accession="")],
        [a, b, replace(b, filing_date=MAY)],
        [a],
        [b],
        [replace(a, report_period=MAY)],
        [a, replace(b, sequence=2)],
        [a, replace(b, entry_count=4)],
        [a, filing(MARCH, "b", AUG, 7, 1, "NEW HOLDINGS")],
        [a, b, replace(b, accession="z")],
        [a, b, replace(b, accession="z", sequence=2, filing_date=MAY)],
    ):
        with pytest.raises(ValueError):
            store_verified_filings("Example", CIK, bad)
        assert rows(client) == before


def test_restatement_replaces_then_supplements(client):
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor,filing_date,ticker,portfolio_pct) VALUES ('Example','2023-05-15','DEMO',1)"
        )
    original = filing(MARCH, "a", MAY, 1)
    restated = filing(MARCH, "b", AUG, 15, 1, "RESTATEMENT", "NEXT")
    # A different instrument must have its own CUSIP.
    restated = replace(restated, positions=(restated.positions[0]._replace(cusip="000000004"), *restated.positions[1:]))
    store_verified_filings("Example", CIK, [restated, original])
    assert not rows(client)
    assert rows(client, "NEXT")[0]["portfolio_pct"] == 15
    addition = filing(MARCH, "c", AUG, 10, 2, "NEW HOLDINGS")
    store_verified_filings("Example", CIK, [addition, original, restated])
    assert rows(client)[0]["portfolio_pct"] == 5
    assert rows(client, "NEXT")[0]["portfolio_pct"] == 7.5


def test_failed_update_does_not_publish_partial_report(client):
    from nuri.core.db import DatabaseError

    original = filing(MARCH, "a", MAY, 1)
    store_verified_filings("Example", CIK, [original])
    with get_db() as c:
        c.execute(
            "CREATE TRIGGER stop_weight BEFORE INSERT ON superinvestor_weights BEGIN SELECT RAISE(ABORT,'stop'); END"
        )
    with pytest.raises(DatabaseError):
        store_verified_filings("Example", CIK, [original, filing(MARCH, "b", AUG, 9, 1, "NEW HOLDINGS")])
    assert rows(client)[0]["portfolio_pct"] == 1
    with get_db() as c:
        assert c.execute("SELECT count(*) FROM superinvestor_lines").fetchone()[0] == 3


def test_unmapped_or_incompatible_rows_do_not_publish(client):
    a = filing(MARCH, "a", MAY, 1)
    for change in (
        {"ticker": ""},
        {"ticker": "REST"},
        {"unit": "X"},
        {"quantity": 0},
        {"cusip": "000000002", "ticker": "REST", "option_side": "Put"},
    ):
        with pytest.raises(ValueError):
            store_verified_filings(
                "Example", CIK, [replace(a, positions=(a.positions[0]._replace(**change), *a.positions[1:]))]
            )
    assert rows(client) == []
    zero = replace(a, positions=tuple(r._replace(amount=0) for r in a.positions), total_value=0)
    store_verified_filings("Example", CIK, [zero])
    assert rows(client)[0]["portfolio_pct"] is None


def test_weights_keep_top_five_and_unrelated_legacy(client):
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) "
            "VALUES ('Example', '2023-08-14', 'OTHER', 9)"
        )
    old = rows(client, "OTHER")
    for i in range(7):
        store_verified_filings(
            "Example" if i == 0 else f"Fund {i}",
            f"{i + 1:010}",
            [filing(JUNE, f"c{i}", AUG, i)],
        )
    assert [r["portfolio_pct"] for r in rows(client)] == [6, 5, 4, 3, 2]
    assert rows(client, "OTHER") == old


def test_latest_verified_period_competes_with_newer_legacy_filings(client):
    store_verified_filings(
        "Example",
        CIK,
        [
            filing(MARCH, "a", MAY, 12),
            filing(JUNE, "b", AUG, 4),
            filing(MARCH, "c", date(2023, 12, 1), 18, 1, "RESTATEMENT"),
        ],
    )
    verified = rows(client)
    assert [r["report_period"] for r in verified] == ["2023-06-30", "2023-03-31"]
    assert verified[1]["filing_date"] == "2023-12-01"
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) "
            "VALUES ('Example', '2023-07-15', 'DEMO', 20), ('Other', '2023-11-15', 'DEMO', 5)"
        )
    assert [r["portfolio_pct"] for r in rows(client)] == [5, 4, 20, 18]
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) "
            "VALUES ('Example', '2023-09-15', 'DEMO', 16), ('Example', '2023-11-15', 'DEMO', 3)"
        )
    result = rows(client)
    assert [r["portfolio_pct"] for r in result] == [5, 3, 20, 18, 16]
    assert result[1]["filing_date"] == "2023-11-15"
    assert result[1]["report_period"] is None


def test_reused_symbol_filters_by_period_before_ranking(client):
    store_verified_filings(
        "Example",
        CIK,
        [
            filing(date(2026, 6, 30), "a", date(2026, 8, 14), 80, ticker="PARA"),
            filing(date(2026, 9, 30), "b", date(2026, 11, 13), 3, ticker="PARA"),
        ],
    )
    with get_db() as c:
        c.executemany(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) VALUES (?, ?, 'PARA', ?)",
            [(f"Fund {i}", "2025-05-14", 90) for i in range(6)] + [("Other", "2026-08-07", 2)],
        )
    assert not rows(client, "PSKY")
    assert [r["portfolio_pct"] for r in rows(client, "PARA")] == [3, 2]
    with get_db() as c:
        assert c.execute("SELECT COUNT(*) FROM superinvestors WHERE ticker='PARA'").fetchone()[0] == 7
        assert c.execute("SELECT COUNT(*) FROM superinvestor_weights WHERE ticker='PARA'").fetchone()[0] == 2


def test_before_and_after_migration(client, tmp_path, monkeypatch):
    from nuri.core import db
    from nuri.core.db import connection

    path = tmp_path / "legacy.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    with monkeypatch.context() as legacy:
        legacy.setattr(connection, "_MIGRATIONS", [m for m in connection._MIGRATIONS if m[0] <= 81])
        db.init_db(path)
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) "
            "VALUES ('Example', '2023-05-15', 'DEMO', NULL)"
        )
    expected = [{"investor": "Example", "portfolio_pct": None, "filing_date": "2023-05-15", "report_period": None}]
    assert rows(client) == expected
    with get_db() as c:
        c.executemany(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) VALUES ('Other', ?, 'DEMO', ?)",
            [(f"2023-0{i}-15", 10 - i) for i in range(1, 7)],
        )
    result = rows(client)
    assert [r["portfolio_pct"] for r in result] == [4, None, 9, 8, 7]
    assert result[1] == expected[0]
    with get_db() as c:
        c.execute(
            "INSERT INTO superinvestors(investor, filing_date, ticker, portfolio_pct) "
            "VALUES ('Example', '2026-08-06', 'PARA', 8), ('Example', '2026-08-07', 'PARA', 1)"
        )
    assert [r["portfolio_pct"] for r in rows(client, "PARA")] == [1]
    db.init_db(path)
    assert rows(client) == result
    assert [r["portfolio_pct"] for r in rows(client, "PARA")] == [1]
