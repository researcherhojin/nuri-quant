"""Offline audit of one manager's pinned SEC archive and a standalone backup."""

import argparse
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from nuri.core.db import DatabaseError
from nuri.core.db.connection import restore_offline_backup
from nuri.core.superinvestor_reports import Position, VerifiedFiling, verify_filings


def _regular(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()


def _check(path: Path, expected: str) -> None:
    if not _regular(path):
        raise ValueError("Unsafe file")
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
            raise ValueError("Checksum mismatch")


def _read(path: Path, expected: str) -> bytes:
    if not _regular(path) or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Invalid archive file")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Checksum mismatch")
    return data


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate key")
    return obj


def _field(node, key, default=None):
    matches = node.findall(".//{*}" + key)
    if not matches and default is not None:
        return default
    if len(matches) != 1 or not matches[0].text:
        raise ValueError("Missing or ambiguous field")
    return matches[0].text.strip()


def _filing(data: bytes, cik: str, acc: str, mapping: dict[str, str]) -> VerifiedFiling:
    text = data.decode("utf-8")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("Unexpected declaration")
    header, _, body = text.partition("</SEC-HEADER>")

    def field(key):
        (result,) = re.findall(r"^\s*" + key + r":\s*(\S+)", header, re.M)
        return result

    primary, table = [ET.fromstring(x.strip()) for x in re.findall(r"<XML>(.*?)</XML>", body, re.S)]
    period = datetime.strptime(field("CONFORMED PERIOD OF REPORT"), "%Y%m%d").date()
    filed = datetime.strptime(field("FILED AS OF DATE"), "%Y%m%d").date()
    form = field("CONFORMED SUBMISSION TYPE")
    amendment = form == "13F-HR/A"
    seq = int(_field(primary, "amendmentNo")) if amendment else 0
    kind = _field(primary, "amendmentType") if amendment else "ORIGINAL"
    # 이 점검기는 2023년 이후 달러 단위의 X0202 주식 공시만 다룬다.
    if (
        field("ACCESSION NUMBER") != acc
        or field("CENTRAL INDEX KEY") != cik
        or _field(primary, "cik") != cik
        or _field(primary, "schemaVersion") != "X0202"
        or period.year < 2023
        or _field(primary, "periodOfReport") != period.strftime("%m-%d-%Y")
        or _field(primary, "reportCalendarOrQuarter") != period.strftime("%m-%d-%Y")
        or _field(primary, "submissionType") != form
        or (amendment and (seq < 1 or kind not in ("NEW HOLDINGS", "RESTATEMENT")))
        or (not amendment and (primary.findall(".//{*}amendmentNo") or primary.findall(".//{*}amendmentType")))
        or form != ("13F-HR/A" if seq else "13F-HR")
        or _field(primary, "isAmendment", "false") != ("true" if seq else "false")
    ):
        raise ValueError("Filing identity mismatch")
    positions = []
    for row in table.findall(".//{*}infoTable"):
        cusip = _field(row, "cusip")
        if _field(row, "sshPrnamtType") != "SH" or _field(row, "putCall", ""):
            raise ValueError("Unsupported instrument")
        positions.append(
            Position(
                cusip,
                _field(row, "titleOfClass"),
                "SH",
                "",
                mapping[cusip],
                int(_field(row, "sshPrnamt")),
                int(_field(row, "value")),
            )
        )
    return VerifiedFiling(
        period,
        acc,
        filed,
        seq,
        kind,
        tuple(positions),
        int(_field(primary, "tableEntryTotal")),
        int(_field(primary, "tableValueTotal")),
        hashlib.sha256(data).hexdigest(),
    )


class AuditFailure(ValueError):
    pass


@contextmanager
def _stage(name):
    try:
        yield
    except AuditFailure:
        raise
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ET.ParseError,
        DatabaseError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise AuditFailure(name) from exc


def read_manifest(folder: Path, manifest_sha256: str) -> dict:
    with _stage("manifest"):
        folder = folder.absolute()
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Expected private directory")
        try:
            if folder.resolve() != folder:
                raise ValueError("Expected canonical path")
        except RuntimeError:
            raise AuditFailure("manifest") from None
        return json.loads(_read(folder / "manifest.json", manifest_sha256), object_pairs_hook=_unique)


def read_filings(folder: Path, spec: dict, *, sizes: dict[str, int] | None = None) -> list[VerifiedFiling]:
    with _stage("archive"):
        files = spec["filings"]
        if (
            not isinstance(files, dict)
            or not files
            or not all(re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", a) for a in files)
        ):
            raise ValueError("Invalid accession list")
        if {p.name for p in folder.glob("*.txt")} != {a + ".txt" for a in files}:
            raise ValueError("Archive coverage mismatch")
        filings = []
        for acc, digest in files.items():
            data = _read(folder / (acc + ".txt"), digest)
            if sizes is not None and len(data) != sizes[acc]:
                raise ValueError("Submission size mismatch")
            filings.append(_filing(data, spec["cik"], acc, spec["mapping"]))
        return filings


def audit(folder: Path, manifest_sha256: str) -> dict:
    spec = read_manifest(folder, manifest_sha256)
    with _stage("backup_checksum"):
        backup = folder / "backup.db"
        _check(backup, spec["backup_sha256"])
    filings = read_filings(folder, spec)
    with _stage("restore"), restore_offline_backup(backup) as restored:
        with _stage("reconciliation"):
            counts = verify_filings(restored, spec["investor"], spec["cik"], filings)
    with _stage("backup_recheck"):
        _check(backup, spec["backup_sha256"])
    with _stage("candidates"):
        candidates = sorted(
            p.name for p in folder.iterdir() if re.fullmatch(r"13f-[0-9a-f]{16}\.part", p.name) and _regular(p)
        )
    return {"status": "ok", **counts, "review_only": candidates}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    try:
        result = audit(args.folder, args.manifest_sha256)
    except AuditFailure as exc:
        print(json.dumps({"status": "failed", "stage": str(exc)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
