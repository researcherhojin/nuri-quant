import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from pathlib import Path
from threading import Barrier

import pytest

from nuri.core.db import get_db, init_db
from nuri.core.db.connection import restore_offline_backup
from nuri.core.superinvestor_reports import Position, VerifiedFiling, store_verified_filings, verify_filings
from scripts.verify.audit_13f import audit, main

CIK = "0000000001"
ACC = "0000000001-25-000001"
RAW = f"""ACCESSION NUMBER: {ACC}
CENTRAL INDEX KEY: {CIK}
CONFORMED PERIOD OF REPORT: 20250331
FILED AS OF DATE: 20250512
CONFORMED SUBMISSION TYPE: 13F-HR
</SEC-HEADER>
<XML><edgarSubmission><cik>{CIK}</cik><schemaVersion>X0202</schemaVersion>
<submissionType>13F-HR</submissionType><periodOfReport>03-31-2025</periodOfReport>
<reportCalendarOrQuarter>03-31-2025</reportCalendarOrQuarter>
<tableEntryTotal>1</tableEntryTotal><tableValueTotal>99</tableValueTotal></edgarSubmission></XML>
<XML><informationTable><infoTable><cusip>000000001</cusip><titleOfClass>COM</titleOfClass>
<sshPrnamtType>SH</sshPrnamtType><sshPrnamt>3</sshPrnamt><value>99</value></infoTable></informationTable></XML>""".encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


ORIGINAL = VerifiedFiling(
    date(2025, 3, 31),
    ACC,
    date(2025, 5, 12),
    0,
    "ORIGINAL",
    (Position("000000001", "COM", "SH", "", "DEMO", 3, 99),),
    1,
    99,
    sha(RAW),
)


def save(path, *batch):
    store_verified_filings("Example", CIK, list(batch), db_path=path)


def snapshot_tables(path):
    with get_db(path) as c:
        return {
            table: list(map(tuple, c.execute(f"SELECT rowid,* FROM superinvestor_{table} ORDER BY rowid")))
            for table in ("reports", "lines", "weights")
        }


@pytest.mark.parametrize("case", ["amendment", "included_quarter", "omitted_quarter"])
def test_legacy_fingerprint_blocks_new_accessions_for_manager(tmp_path, case):
    path = tmp_path / "test.db"
    init_db(path)
    save(path, ORIGINAL)
    legacy = replace(ORIGINAL, source_sha256=None)
    fields = ("2025-03-31", "2025-05-12", 0, "ORIGINAL")
    with get_db(path) as c:
        c.execute("UPDATE superinvestor_reports SET digest=?", (sha(json.dumps([fields, legacy.positions]).encode()),))
    before = snapshot_tables(path)
    save(path, legacy)
    assert snapshot_tables(path) == before
    with pytest.raises(ValueError, match="Conflicting accession"):
        save(path, ORIGINAL)
    addition = replace(
        ORIGINAL,
        sequence=1,
        kind="NEW HOLDINGS",
        accession="more",
        positions=(Position("000000002", "COM", "SH", "", "NEXT", 3, 99),),
        source_sha256=sha(b"addition"),
    )
    other = replace(ORIGINAL, report_period=date(2025, 6, 30), filing_date=date(2025, 8, 12), accession="other")
    batch = {"amendment": [addition, legacy], "included_quarter": [other, legacy], "omitted_quarter": [other]}
    with pytest.raises(ValueError, match="source fingerprint"):
        save(path, *batch[case])
    assert snapshot_tables(path) == before
    store_verified_filings("Other", "0000000002", [other], db_path=path)


def test_fingerprint_preflight_precedes_first_insert(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    with get_db(path) as c:
        c.execute("""CREATE TRIGGER stop_write BEFORE INSERT ON superinvestor_reports
                     BEGIN SELECT RAISE(ABORT,'unexpected insert'); END""")
    addition = replace(ORIGINAL, sequence=1, kind="NEW HOLDINGS", accession="more", source_sha256=None)
    with pytest.raises(ValueError, match="source fingerprint"):
        save(path, ORIGINAL, addition)


def test_source_hashed_quarters_can_be_added_independently(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    save(path, ORIGINAL)
    save(path, replace(ORIGINAL, report_period=date(2025, 6, 30), filing_date=date(2025, 8, 12), accession="other"))
    assert len(snapshot_tables(path)["reports"]) == 2


def test_concurrent_idempotency_and_conflict(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    with get_db(path) as c:
        c.executescript("""CREATE TABLE writes(period TEXT);
        CREATE TRIGGER count_weights AFTER INSERT ON superinvestor_weights
        BEGIN INSERT INTO writes VALUES(NEW.report_period); END;""")
    gate = Barrier(2)

    def race(f):
        gate.wait(timeout=10)
        try:
            save(path, f)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(race, [ORIGINAL, ORIGINAL])) == [True, True]
        assert list(pool.map(race, [ORIGINAL, replace(ORIGINAL, source_sha256="a" * 64)])) == [True, False]
    with pytest.raises(ValueError, match="Conflicting accession"):
        store_verified_filings("Other", "0000000002", [ORIGINAL], db_path=path)
    with get_db(path) as c:
        assert c.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM superinvestor_reports").fetchone()[0] == 1


def test_only_changed_period_is_republished(tmp_path):
    path = tmp_path / "test.db"
    init_db(path)
    other = replace(ORIGINAL, report_period=date(2025, 6, 30), filing_date=date(2025, 8, 12), accession="other")
    addition = replace(ORIGINAL, filing_date=other.filing_date, sequence=1, kind="NEW HOLDINGS", accession="more")
    save(path, ORIGINAL, other)
    with get_db(path) as c:
        c.execute("""CREATE TRIGGER unchanged BEFORE DELETE ON superinvestor_weights
                     WHEN OLD.report_period='2025-06-30' BEGIN SELECT RAISE(ABORT,'rewrite'); END""")
    save(path, addition, other, ORIGINAL, addition)
    save(path, ORIGINAL, other, addition)
    with get_db(path) as c:
        assert c.execute("SELECT COUNT(*) FROM superinvestor_weights").fetchone()[0] == 2
        assert c.execute("SELECT COUNT(*) FROM superinvestor_lines").fetchone()[0] == 3


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE superinvestor_weights SET portfolio_pct=42",
        "UPDATE superinvestor_lines SET quantity=4",
        "UPDATE superinvestor_reports SET filing_date='2025-05-13'",
    ],
)
def test_retry_refuses_drift(tmp_path, sql):
    path = tmp_path / "test.db"
    init_db(path)
    save(path, ORIGINAL)
    with get_db(path) as c:
        c.execute(sql)
    with pytest.raises(ValueError):
        save(path, ORIGINAL)


def bundle(folder, raw=RAW):
    path = folder / "backup.db"
    init_db(path)
    save(path, ORIGINAL)
    (folder / (ACC + ".txt")).write_bytes(raw)
    spec = {
        "investor": "Example",
        "cik": CIK,
        "mapping": {"000000001": "DEMO"},
        "filings": {ACC: sha(raw)},
        "backup_sha256": sha(path.read_bytes()),
    }
    data = json.dumps(spec).encode()
    (folder / "manifest.json").write_bytes(data)
    return sha(data)


def test_restore_rejects_orphaned_filing_lines(tmp_path):
    path = tmp_path.resolve() / "test.db"
    init_db(path)
    save(path, ORIGINAL)
    with get_db(path) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("DELETE FROM superinvestor_reports")
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("PRAGMA foreign_key_check").fetchone()[0] == "superinvestor_lines"
    with pytest.raises(ValueError, match="Invalid backup"), restore_offline_backup(path):
        pytest.fail("Restored orphaned filing lines")


@pytest.mark.parametrize(
    "extra_quarter, error", [("archive", "Archive coverage mismatch"), ("database", "Unexpected stored rows")]
)
def test_verify_requires_same_quarters_in_archive_and_database(tmp_path, extra_quarter, error):
    path = tmp_path / "test.db"
    init_db(path)
    june = replace(ORIGINAL, report_period=date(2025, 6, 30), filing_date=date(2025, 8, 12), accession="june")
    save(path, ORIGINAL)
    archive = [ORIGINAL]
    if extra_quarter == "archive":
        archive.append(june)
    else:
        save(path, june)
    with get_db(path, readonly=True) as c, pytest.raises(ValueError, match=error):
        verify_filings(c, "Example", CIK, archive)


def test_read_only_restore_and_candidates(tmp_path):
    folder = tmp_path.resolve()
    pin = bundle(folder)
    candidate = "13f-0123456789abcdef.part"
    (folder / candidate).write_bytes(b"")
    (folder / "13f-0123456789abcdee.part").symlink_to(folder / "backup.db")
    (folder / "other.part").touch()

    def snapshot():
        return {p.name: (p.stat().st_mtime_ns, sha(p.read_bytes())) for p in folder.iterdir()}

    before = snapshot()
    for _ in range(2):
        assert audit(folder, pin) == dict(status="ok", reports=1, lines=1, weights=1, review_only=[candidate])
    assert before == snapshot()


def test_folder_loop_reports_only_manifest_stage(tmp_path):
    folder = tmp_path / "private-loop"
    folder.symlink_to(folder, target_is_directory=True)
    result = subprocess.run(
        [sys.executable, "-m", "scripts.verify.audit_13f", str(folder), "--manifest-sha256", "0" * 64],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 1
    assert result.stderr == ""
    assert json.loads(result.stdout) == {"status": "failed", "stage": "manifest"}


def test_resolve_error_is_redacted(tmp_path, monkeypatch, capsys):
    def fail(path):
        raise RuntimeError(str(path))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", fail)
        patch.setattr(sys, "argv", ["audit", str(tmp_path), "--manifest-sha256", "0" * 64])
        assert main() == 1
    result = capsys.readouterr()
    assert result.err == ""
    assert json.loads(result.out) == {"status": "failed", "stage": "manifest"}


@pytest.mark.parametrize(
    "old,new",
    [
        (b"X0202", b"X0101"),
        (b"99", b"98"),
        (b"20250331", b"20250630"),
        (b"SH", b"PRN"),
        (b"13F-HR", b"13F-HR/A"),
        (b"<XML>", b"<XML><!DOCTYPE bad>"),
        (b"</SEC-HEADER>", b"additional header\n</SEC-HEADER>"),
    ],
)
def test_repinned_source_still_must_match_database(tmp_path, old, new):
    folder = tmp_path.resolve()
    pin = bundle(folder, RAW.replace(old, new))
    with pytest.raises(ValueError):
        audit(folder, pin)


@pytest.mark.parametrize("problem", ["pin", "wal", "backup", "missing", "link", "extra", "permissions", "invalid_db"])
def test_fail_closed_without_disclosing_details(tmp_path, problem, monkeypatch, capsys):
    folder = tmp_path.resolve()
    pin = bundle(folder)
    path = folder / "backup.db"
    if problem == "pin":
        pin = "0" * 64
    elif problem == "wal":
        (folder / "backup.db-wal").touch()
    elif problem == "backup":
        path.write_bytes(b"invalid")
    elif problem == "missing":
        (folder / (ACC + ".txt")).rename(folder / "unknown")
    elif problem == "link":
        path.rename(folder / "copy")
        path.symlink_to(folder / "copy")
    elif problem == "extra":
        (folder / "unexpected.txt").touch()
    elif problem == "permissions":
        folder.chmod(0o755)
    elif problem == "invalid_db":
        path.write_bytes(b"invalid")
        manifest = folder / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["backup_sha256"] = sha(path.read_bytes())
        manifest.write_text(json.dumps(data))
        pin = sha(manifest.read_bytes())
    monkeypatch.setattr(sys, "argv", ["audit", str(folder), "--manifest-sha256", pin])
    assert main() == 1
    result = capsys.readouterr()
    stages = {
        "permissions": "manifest",
        "pin": "manifest",
        "wal": "restore",
        "invalid_db": "restore",
        "missing": "archive",
        "extra": "archive",
    }
    assert json.loads(result.out) == {"status": "failed", "stage": stages.get(problem, "backup_checksum")}
    assert all(x not in result.out + result.err for x in (ACC, CIK, "DEMO", str(folder)))


@pytest.mark.parametrize(
    "change", [{"entry_count": 1.0}, {"total_value": 99.0}, {"source_sha256": None}, {"source_sha256": "x" * 64}]
)
def test_invalid_cover_or_fingerprint(tmp_path, change):
    path = tmp_path / "test.db"
    init_db(path)
    with pytest.raises(ValueError):
        save(path, replace(ORIGINAL, **change))
    with get_db(path) as c:
        assert c.execute("SELECT count(*) FROM superinvestor_reports").fetchone()[0] == 0


def test_duplicate_manifest_and_missing_period(tmp_path):
    folder = tmp_path.resolve()
    bundle(folder)
    path = folder / "backup.db"
    manifest = folder / "manifest.json"
    spec = json.loads(manifest.read_bytes())
    raw = manifest.read_text().replace("{", '{"cik":"0000000001",', 1)
    manifest.write_text(raw)
    with pytest.raises(ValueError, match="manifest"):
        audit(folder, sha(raw.encode()))
    with get_db(path) as c:
        c.execute("DELETE FROM superinvestor_weights")
    spec["backup_sha256"] = sha(path.read_bytes())
    manifest.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="reconciliation"):
        audit(folder, sha(manifest.read_bytes()))
