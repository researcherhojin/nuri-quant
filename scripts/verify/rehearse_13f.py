"""Replay Berkshire's pinned public SEC history in a new, disposable SQLite database."""

import argparse
import json
import re
from datetime import date, datetime
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from nuri.core.db import get_db, init_db
from nuri.core.superinvestor_reports import VerifiedFiling, store_verified_filings, verify_filings
from scripts.verify.audit_13f import AuditFailure, _read, _stage, _unique, read_filings, read_manifest

CIK = "0001067983"
INVESTOR = "Warren Buffett"
START = date(2023, 3, 31)


class Submission(NamedTuple):
    period: date
    filed: date
    form: str
    accepted: datetime
    size: int


def submission_index(raw: bytes) -> dict[str, Submission]:
    submissions = json.loads(raw, object_pairs_hook=_unique)
    history = submissions["filings"]
    recent = history["recent"]
    if (
        submissions["cik"] != CIK
        or min(map(date.fromisoformat, recent["filingDate"])) >= START
        or any(date.fromisoformat(page["filingTo"]) >= START for page in history["files"])
    ):
        raise ValueError("Incomplete submissions window")

    expected = {}
    columns = ("form", "accessionNumber", "reportDate", "filingDate", "acceptanceDateTime", "size")
    for form, acc, period, day, accepted, size in zip(*(recent[k] for k in columns), strict=True):
        if not form.startswith("13F"):
            continue
        filed = date.fromisoformat(day)
        if filed < START:
            continue
        report = date.fromisoformat(period)
        stamp = datetime.fromisoformat(accepted)
        if (
            form not in ("13F-HR", "13F-HR/A")
            or report < START
            or stamp.tzinfo is None
            or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", acc)
            or acc in expected
            or type(size) is not int
            or not 0 < size <= 32 * 1024 * 1024
        ):
            raise ValueError("Unsupported or duplicate submission")
        expected[acc] = Submission(report, filed, form, stamp, size)
    return expected


def collect_refresh(folder: Path, manifest_sha256: str) -> list[VerifiedFiling]:
    """Require the entire SEC window, including amendments outside the latest quarters."""
    spec = read_manifest(folder, manifest_sha256)
    with _stage("submissions"):
        if (spec["cik"], spec["investor"], spec["value_unit"]) != (CIK, INVESTOR, "USD"):
            raise ValueError("Unsupported manager or value unit")
        raw = _read(folder / "submissions.json", spec["submissions_sha256"])
        expected = submission_index(raw)
    return validate_archive(folder, spec, expected)


def validate_archive(folder: Path, spec: dict, expected: dict[str, Submission]) -> list[VerifiedFiling]:
    with _stage("submissions"):
        if expected.keys() != spec["filings"].keys():
            raise ValueError("Incomplete SEC archive")

    filings = read_filings(folder, spec, sizes={acc: row.size for acc, row in expected.items()})
    with _stage("sequence"):
        filings.sort(key=lambda f: expected[f.accession].accepted)
        next_sequence: dict[date, int] = {}
        previous = None
        for f in filings:
            row = expected[f.accession]
            if (
                (f.report_period, f.filing_date) != (row.period, row.filed)
                or row.form != ("13F-HR/A" if f.sequence else "13F-HR")
                or f.sequence != next_sequence.get(row.period, 0)
                or (previous and (row.filed < previous.filed or row.accepted == previous.accepted))
            ):
                raise ValueError("SEC identity or amendment order mismatch")
            previous = row
            next_sequence[row.period] = f.sequence + 1
        last = max(next_sequence)
        if len(next_sequence) != (last.year - START.year) * 4 + last.month // 3:
            raise ValueError("Missing quarter")
    return filings


def rehearse(folder: Path, manifest_sha256: str) -> dict:
    filings = collect_refresh(folder, manifest_sha256)
    with _stage("replay"), TemporaryDirectory() as tmp:
        path = Path(tmp) / "rehearsal.db"
        init_db(path)
        archive: list[VerifiedFiling] = []
        for _, batch in groupby(filings, key=lambda f: f.filing_date):
            archive.extend(batch)
            store_verified_filings(INVESTOR, CIK, archive, db_path=path, full_archive=True)
        store_verified_filings(INVESTOR, CIK, archive, db_path=path, full_archive=True)
        with get_db(path, readonly=True) as conn:
            counts = verify_filings(conn, INVESTOR, CIK, archive)
    return {"status": "rehearsed", "quarters": len({f.report_period for f in filings}), **counts}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    try:
        result = rehearse(args.folder, args.manifest_sha256)
    except AuditFailure as exc:
        print(json.dumps({"status": "failed", "stage": str(exc)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
