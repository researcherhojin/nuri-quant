"""One explicit Berkshire 13F refresh. Emit one JSON run record on stdout."""

import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from zoneinfo import ZoneInfo

import requests

from nuri.collectors.superinvestors import EDGAR_IDENTITY
from nuri.core.superinvestor_reports import store_verified_filings
from nuri.core.timezone import utc_now
from scripts.verify.audit_13f import AuditFailure, _regular, _stage, _unique
from scripts.verify.rehearse_13f import CIK, INVESTOR, submission_index, validate_archive

SUBMISSIONS = f"https://data.sec.gov/submissions/CIK{CIK}.json"
ARCHIVE = f"https://www.sec.gov/Archives/edgar/data/{int(CIK)}"
LIMIT = 32 * 1024 * 1024


class ReviewedMapping(dict):
    def __init__(self, data: bytes, pin: str):
        if len(data) > LIMIT or hashlib.sha256(data).hexdigest() != pin:
            raise ValueError("Mapping digest mismatch")
        mapping = json.loads(data, object_pairs_hook=_unique)
        if not isinstance(mapping, dict) or not mapping:
            raise ValueError("Missing mapping")
        for cusip, ticker in mapping.items():
            if not re.fullmatch("[A-Z0-9]{9}", cusip) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,15}", ticker):
                raise ValueError("Invalid mapping")
        super().__init__(mapping)
        self.missing: set[str] = set()

    def __missing__(self, key):
        if not re.fullmatch("[A-Z0-9]{9}", key):
            raise ValueError("Invalid CUSIP")
        self.missing.add(key)
        return ""


def _download(session, url, limit=LIMIT):
    sleep(0.5)
    with session.get(url, timeout=(5, 30), allow_redirects=False, stream=True) as response:
        if response.status_code != 200 or "Content-Range" in response.headers:
            raise ValueError("Incomplete response")
        data = bytearray()
        for chunk in response.iter_content(65536):
            if len(data) + len(chunk) > limit:
                raise ValueError("Oversize response")
            data.extend(chunk)
        return bytes(data)


def _collect(folder: Path, mapping: ReviewedMapping):
    with requests.Session() as session:
        session.trust_env = False
        session.headers["User-Agent"] = EDGAR_IDENTITY
        with _stage("submissions"):
            expected = submission_index(_download(session, SUBMISSIONS))
        files = {}
        with _stage("download"):
            for acc, row in expected.items():
                url = f"{ARCHIVE}/{acc.replace('-', '')}/{acc}.txt"
                data = _download(session, url, row.size)
                accepted = row.accepted.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d%H%M%S")
                if (
                    len(data) != row.size
                    or not data.startswith(f"<SEC-DOCUMENT>{acc}.txt".encode())
                    or not data.rstrip().endswith(b"</SEC-DOCUMENT>")
                    or re.findall(rb"^<ACCEPTANCE-DATETIME>([0-9]+)\s*$", data, re.M) != [accepted.encode()]
                ):
                    raise ValueError("Incomplete or mismatched filing")
                (folder / f"{acc}.txt").write_bytes(data)
                files[acc] = hashlib.sha256(data).hexdigest()
        with _stage("recheck"):
            if submission_index(_download(session, SUBMISSIONS)) != expected:
                raise ValueError("Submissions changed during collection")
    return validate_archive(folder, {"cik": CIK, "filings": files, "mapping": mapping}, expected)


def refresh(db_path: Path, mapping_path: Path, pin: str) -> dict:
    with _stage("target"):
        if not db_path.is_absolute() or not _regular(db_path) or db_path.resolve(strict=True) != db_path:
            raise ValueError("Expected an existing database")
        target = db_path.stat()

    with _stage("mapping"):
        if not _regular(mapping_path):
            raise ValueError("Expected a regular mapping file")
        with mapping_path.open("rb") as source:
            # Serialize SEC requests across processes sharing the approved mapping.
            fcntl.flock(source, fcntl.LOCK_EX)
            mapping = ReviewedMapping(source.read(LIMIT + 1), pin)
            with _stage("collection"), TemporaryDirectory() as tmp:
                filings = _collect(Path(tmp), mapping)
    if mapping.missing:
        return {"status": "failed", "stage": "mapping", "cusip_review": sorted(mapping.missing)}
    with _stage("store"):
        if not os.path.samestat(target, db_path.lstat()):
            raise ValueError("Target changed")
        added = store_verified_filings(INVESTOR, CIK, filings, db_path=db_path, full_archive=True)
    return {"status": "updated" if added else "unchanged", "added": added, "reports": len(filings)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--mapping", required=True, type=Path)
    parser.add_argument("--mapping-sha256", required=True)
    args = parser.parse_args()
    try:
        result = refresh(args.db, args.mapping, args.mapping_sha256)
    except AuditFailure as exc:
        result = {"status": "failed", "stage": str(exc)}
    print(json.dumps({"finished_at": utc_now().isoformat(), **result}, sort_keys=True))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
