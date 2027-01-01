import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier

import pytest

from nuri.core.db import get_db, init_db
from nuri.core.superinvestor_reports import filing_digest, store_verified_filings
from scripts.verify import rehearse_13f as refresh
from scripts.verify.audit_13f import AuditFailure
from scripts.verify.rehearse_13f import CIK, INVESTOR, collect_refresh

MARCH = "2023-03-31"
JUNE = "2023-06-30"
MAY = "2023-05-15"
AUG = "2023-08-14"
ROWS = [
    (MARCH, MAY, 0, "ORIGINAL", 1, 90),
    (MARCH, AUG, 1, "RESTATEMENT", 2, 30),
    (MARCH, AUG, 2, "NEW HOLDINGS", 3, 70),
    (JUNE, AUG, 0, "ORIGINAL", 3, 50),
]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def bundle(folder, rows=ROWS, *, change=None, edit=None):
    recent = dict(form=[], accessionNumber=[], reportDate=[], filingDate=[], acceptanceDateTime=[], size=[])
    submissions = {"cik": CIK, "filings": {"recent": recent, "files": []}}
    files = {}
    for i, (period, day, seq, kind, security, value) in enumerate(rows, 1):
        acc = f"0000000001-23-{i:06d}"
        form = "13F-HR/A" if seq else "13F-HR"
        quarter = date.fromisoformat(period).strftime("%m-%d-%Y")
        amendment = ""
        if seq:
            amendment = (
                f"<isAmendment>true</isAmendment><amendmentNo>{seq}</amendmentNo><amendmentType>{kind}</amendmentType>"
            )
        raw = f"""ACCESSION NUMBER: {acc}
CENTRAL INDEX KEY: {CIK}
CONFORMED PERIOD OF REPORT: {period.replace("-", "")}
FILED AS OF DATE: {day.replace("-", "")}
CONFORMED SUBMISSION TYPE: {form}
</SEC-HEADER>
<XML><edgarSubmission><cik>{CIK}</cik><schemaVersion>X0202</schemaVersion>
<submissionType>{form}</submissionType><periodOfReport>{quarter}</periodOfReport>
<reportCalendarOrQuarter>{quarter}</reportCalendarOrQuarter>{amendment}
<tableEntryTotal>1</tableEntryTotal><tableValueTotal>{value}</tableValueTotal></edgarSubmission></XML>
<XML><informationTable><infoTable><cusip>{security:09d}</cusip><titleOfClass>COM</titleOfClass>
<sshPrnamtType>SH</sshPrnamtType><sshPrnamt>3</sshPrnamt><value>{value}</value></infoTable></informationTable></XML>""".encode()
        if edit:
            raw = raw.replace(*edit)
        (folder / (acc + ".txt")).write_bytes(raw)
        files[acc] = sha(raw)
        for column, item in zip(recent.values(), (form, acc, period, day, f"{day}T20:00:0{i}Z", len(raw)), strict=True):
            column.insert(0, item)
    for older in [("13F-HR", "prior", "2022-12-31", "2023-02-14", "", 1), ("10-K", "older", "", "2023-02-01", "", 1)]:
        for column, item in zip(recent.values(), older, strict=True):
            column.append(item)
    spec = {
        "cik": CIK,
        "investor": INVESTOR,
        "value_unit": "USD",
        "mapping": {"000000001": "OLD", "000000002": "NEXT", "000000003": "DEMO"},
        "filings": files,
    }
    if change:
        change(spec, submissions, recent)
    data = json.dumps(submissions).encode()
    (folder / "submissions.json").write_bytes(data)
    spec["submissions_sha256"] = sha(data)
    manifest = json.dumps(spec).encode()
    (folder / "manifest.json").write_bytes(manifest)
    return sha(manifest)


def publish(path, filings):
    store_verified_filings(INVESTOR, CIK, filings, db_path=path, full_archive=True)


def snapshot(path):
    with get_db(path, readonly=True) as conn:
        return {
            table: list(map(tuple, conn.execute(f"SELECT rowid,* FROM {table} ORDER BY rowid")))
            for table in ("superinvestor_reports", "superinvestor_lines", "superinvestor_weights", "superinvestors")
        }


def test_replay_batches_whole_filing_dates_in_isolation(tmp_path, monkeypatch, capsys):
    folder = tmp_path.resolve()
    pin = bundle(folder)
    calls = []

    def observe(name, cik, filings, *, db_path, full_archive):
        assert (name, cik, full_archive) == (INVESTOR, CIK, True)
        calls.append((db_path, len(filings)))
        publish(db_path, filings)

    monkeypatch.setattr(refresh, "store_verified_filings", observe)
    monkeypatch.setattr(sys, "argv", ["rehearse", str(folder), "--manifest-sha256", pin])
    assert refresh.main() == 0
    assert json.loads(capsys.readouterr().out) == dict(status="rehearsed", reports=4, lines=4, quarters=2, weights=3)
    assert [n for _, n in calls] == [1, 4, 4]
    assert all(not path.exists() for path, _ in calls)
    with get_db(readonly=True) as conn:
        assert not conn.execute("SELECT * FROM superinvestor_reports").fetchall()


def test_scheduled_collection_remains_legacy_only(tmp_path, monkeypatch):
    from nuri.collectors.superinvestors import SUPERINVESTORS, SuperinvestorCollector
    from nuri.core import db
    from nuri.scheduler import _dispatch_collector

    assert SUPERINVESTORS[INVESTOR] == CIK
    folder = tmp_path.resolve()
    monkeypatch.setattr(db, "DB_PATH", folder / "scheduled.db")
    init_db(db.DB_PATH)
    publish(db.DB_PATH, collect_refresh(folder, bundle(folder)))
    before = snapshot(db.DB_PATH)
    record = dict(
        investor=INVESTOR,
        filing_date=AUG,
        ticker="DEMO",
        shares=1,
        market_value=2,
        portfolio_pct=3,
        issuer_name="Example",
    )
    monkeypatch.setattr(SuperinvestorCollector, "collect", lambda self: [record])
    assert _dispatch_collector("superinvestors") == 1
    after = snapshot(db.DB_PATH)
    assert len(after.pop("superinvestors")) == 1
    assert not before.pop("superinvestors")
    assert before == after


def test_exact_source_and_projection_survive_conflicts_and_replay(tmp_path):
    folder = tmp_path.resolve()
    filings = collect_refresh(folder, bundle(folder))
    first = filings[0]
    raw = (folder / (first.accession + ".txt")).read_bytes()
    assert filing_digest(first) == sha(json.dumps([(MARCH, MAY, 0, "ORIGINAL"), first.positions, sha(raw)]).encode())
    path = folder / "test.db"
    init_db(path)
    with get_db(path) as conn:
        conn.execute("INSERT INTO superinvestors(investor,filing_date,ticker) VALUES (?,?,'DEMO')", (INVESTOR, AUG))
    before = snapshot(path)
    publish(path, filings)
    after = snapshot(path)
    assert before["superinvestors"] == after["superinvestors"]
    assert sorted(row[2:] for row in after["superinvestor_weights"]) == [
        (MARCH, "DEMO", 70.0),
        (MARCH, "NEXT", 30.0),
        (JUNE, "DEMO", 100.0),
    ]
    with get_db(path) as conn:
        conn.execute("""CREATE TRIGGER no_rewrite BEFORE INSERT ON superinvestor_weights
                        BEGIN SELECT RAISE(ABORT,'rewrite'); END""")
    publish(path, filings)
    repinned = collect_refresh(folder, bundle(folder, edit=(b"</SEC-HEADER>", b"\n</SEC-HEADER>")))
    for batch in (repinned, filings[:-1], filings + [first], [filings[-1]]):
        with pytest.raises(ValueError):
            publish(path, batch)
    assert snapshot(path) == after


def test_concurrent_refresh_and_rollback_of_both_quarters(tmp_path):
    folder = tmp_path.resolve()
    filings = collect_refresh(folder, bundle(folder))
    path = folder / "test.db"
    init_db(path)
    publish(path, filings[:1])
    before = snapshot(path)
    with get_db(path) as conn:
        conn.execute("""CREATE TRIGGER damage AFTER INSERT ON superinvestor_weights
                        BEGIN UPDATE superinvestor_weights SET portfolio_pct=1; END""")
    with pytest.raises(ValueError, match="Stored weights differ"):
        publish(path, filings)
    assert snapshot(path) == before
    with get_db(path) as conn:
        conn.execute("DROP TRIGGER damage")
        conn.executescript("""CREATE TABLE writes(period TEXT);
            CREATE TRIGGER count_writes AFTER INSERT ON superinvestor_weights
            BEGIN INSERT INTO writes VALUES(NEW.report_period); END;""")
    gate = Barrier(2)

    def race(batch):
        gate.wait(timeout=10)
        try:
            publish(path, batch)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(race, [filings, filings])) == [True, True]
        assert list(pool.map(race, [filings, filings[:-1]])) == [True, False]
    with get_db(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 3
    with pytest.raises(ValueError, match="explicit"):
        publish(None, filings)
    with pytest.raises(ValueError, match="fingerprint"):
        publish(
            path,
            [
                replace(
                    filings[-1],
                    accession="more",
                    source_sha256=None,
                    report_period=date(2023, 9, 30),
                    filing_date=date(2023, 11, 14),
                )
            ],
        )


@pytest.mark.parametrize(
    "change",
    [
        lambda s, d, r: s.update(investor="Other"),
        lambda s, d, r: s.update(value_unit="THOUSANDS"),
        lambda s, d, r: d.update(cik="0000000001"),
        lambda s, d, r: d["filings"]["files"].append({"filingTo": MAY}),
        lambda s, d, r: r["form"].pop(),
        lambda s, d, r: r["size"].__setitem__(0, 1),
        lambda s, d, r: r["form"].__setitem__(0, "13F-NT"),
        lambda s, d, r: r["form"].__setitem__(0, "13F-HR/A"),
        lambda s, d, r: r["accessionNumber"].__setitem__(1, r["accessionNumber"][0]),
        lambda s, d, r: r["reportDate"].__setitem__(0, MARCH),
        lambda s, d, r: r["filingDate"].__setitem__(0, MAY),
        lambda s, d, r: r["acceptanceDateTime"].__setitem__(2, AUG + "T20:00:05Z"),
        lambda s, d, r: r["acceptanceDateTime"].__setitem__(2, r["acceptanceDateTime"][1]),
        lambda s, d, r: s["filings"].pop(list(s["filings"])[2]),
    ],
)
def test_reject_partial_or_mismatched_index(tmp_path, change):
    folder = tmp_path.resolve()
    with pytest.raises(AuditFailure, match="submissions|sequence|archive"):
        collect_refresh(folder, bundle(folder, change=change))


@pytest.mark.parametrize("rows", [ROWS[1:], ROWS[:1] + ROWS[2:], ROWS + [ROWS[-1]], [ROWS[-1]]])
def test_reject_missing_original_gap_or_duplicate(tmp_path, rows):
    folder = tmp_path.resolve()
    with pytest.raises(AuditFailure, match="sequence"):
        collect_refresh(folder, bundle(folder, rows))


@pytest.mark.parametrize(
    "edit",
    [
        (b"X0202", b"X0101"),
        (b"SH", b"PRN"),
        (b"<cusip>", b"<putCall>Put</putCall><cusip>"),
        (b"000000003", b"000000004"),
        (b"RESTATEMENT", b"UNKNOWN"),
        (b"<amendmentNo>1", b"<amendmentNo>0"),
        (b"<tableEntryTotal>", b"<amendmentNo>0</amendmentNo><tableEntryTotal>"),
        (b"<value>90", b"<value>91"),
    ],
)
def test_reject_rehashed_invalid_filing_without_details(tmp_path, edit, monkeypatch, capsys):
    folder = tmp_path.resolve()
    pin = bundle(folder, edit=edit)
    monkeypatch.setattr(sys, "argv", ["rehearse", str(folder), "--manifest-sha256", pin])
    assert refresh.main() == 1
    out = capsys.readouterr()
    assert not out.err
    result = json.loads(out.out)
    assert result in (dict(status="failed", stage="archive"), dict(status="failed", stage="replay"))
