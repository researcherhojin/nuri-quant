#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════
# Nuri-Quant DB 복원 — 백업에서 portfolio.db 복원
#
# 사용법:
#   bash scripts/db/restore.sh                    # 최신 백업 복원
#   bash scripts/db/restore.sh portfolio_20260330_120000.db  # 특정 백업 복원
#   NURI_DB_PATH=data/other.db bash scripts/db/restore.sh    # 저장소 루트 기준
# 백업은 NURI_DB_PATH와 무관하게 저장소 루트의 data/backups에서 선택한다.
# 복원 전에 대상 DB를 사용하는 서비스를 모두 중지한다.
# cspell:words shutil fetchall lexists samefile copyfile fcntl lockf fstat samestat NOTADB mkdtemp contextmanager fileno EAGAIN EACCES
# ═══════════════════════════════════════════════════════
set -euo pipefail

# 심볼릭 링크로 실행해도 실제 스크립트 위치를 쓴다. 링크 위치를 기준으로 잡으면
# 엉뚱한 트리의 DB 를 덮어쓴다. CDPATH 가 있으면 cd 가 경로를 stdout 에 찍으므로 비운다.
SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
    LINK_DIR="$(CDPATH="" cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"
    SOURCE="$(readlink "$SOURCE")"
    # 상대 링크는 링크가 있는 디렉터리 기준
    [[ "$SOURCE" == /* ]] || SOURCE="$LINK_DIR/$SOURCE"
done
SCRIPT_DIR="$(CDPATH="" cd -P "$(dirname "$SOURCE")" >/dev/null 2>&1 && pwd)"
PROJECT_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"

# 저장소 루트가 아니면 DB 를 건드리기 전에 중단한다
if [ ! -f "$PROJECT_DIR/pyproject.toml" ] || [ ! -d "$PROJECT_DIR/nuri" ]; then
    echo "❌ 저장소 루트가 아님 (pyproject.toml 또는 nuri/ 없음): $PROJECT_DIR" >&2
    exit 1
fi

BACKUP_DIR="$PROJECT_DIR/data/backups"
DB_FILE="${NURI_DB_PATH:-$PROJECT_DIR/data/portfolio.db}"
[[ "$DB_FILE" == /* ]] || DB_FILE="$PROJECT_DIR/$DB_FILE"

# 백업 파일 선택. backup 파일은 portfolio_YYYYMMDD_HHMMSS.db 포맷이라 파일명
# 사전순 = 시간순. find + sort로 ls 파싱 회피 (SC2012).
if [ -n "${1:-}" ]; then
    BACKUP_FILE="$BACKUP_DIR/$1"
elif [ -d "$BACKUP_DIR" ]; then
    BACKUP_FILE=$(find "$BACKUP_DIR" -maxdepth 1 -name "portfolio_*.db" -type f 2>/dev/null \
        | sort -r | sed -n '1p')
else
    BACKUP_FILE=""
fi

if [ -z "$BACKUP_FILE" ] || [ ! -f "$BACKUP_FILE" ]; then
    echo "❌ 백업 파일 없음: $BACKUP_FILE"
    echo "사용 가능한 백업:"
    find "$BACKUP_DIR" -maxdepth 1 -name "portfolio_*.db" -type f 2>/dev/null \
        | sort -r | sed -n '1,5p' \
        | awk '{print "  " $0}' \
        || echo "  (없음)"
    exit 1
fi

echo "복원할 백업: $(basename "$BACKUP_FILE")"

PYTHON="$PROJECT_DIR/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="python3"

echo "⚠️  복원 전에 대상 DB를 사용하는 서비스를 모두 중지해야 합니다." >&2
"$PYTHON" - "$BACKUP_FILE" "$BACKUP_DIR" "$DB_FILE" <<'PY'
import errno
import fcntl
import hashlib
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp


SIDECARS = ("-wal", "-shm", "-journal")


class IntegrityError(ValueError):
    pass


def verify_checksum(backup, staged):
    checksum = backup.with_name(backup.name + ".sha256")
    if not checksum.is_file():
        print("⚠️  Checksum 파일 없음 (검증 생략)")
        return

    digest = hashlib.sha256()
    with staged.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(block)
    if checksum.read_bytes().lower().split()[:1] != [digest.hexdigest().encode()]:
        raise ValueError("Checksum 불일치 — 백업 파일 손상 가능")
    print("✅ Checksum 검증 통과")


def check_integrity(conn, label):
    try:
        if conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]:
            return
    except sqlite3.Error as exc:
        raise ValueError(f"{label} integrity_check 실패: {exc}") from exc
    raise IntegrityError(f"{label} integrity_check 실패")


def sidecars(db):
    return [Path(f"{db}{suffix}") for suffix in SIDECARS if os.path.lexists(f"{db}{suffix}")]


def require_clean_sidecars(db):
    if sidecars(db):
        raise ValueError("대상 DB의 사이드카 파일이 남아 있습니다. DB와 함께 보존하고 상태를 점검하세요.")


def sqlite_cause(exc):
    return exc.__cause__ if isinstance(exc.__cause__, sqlite3.Error) else exc


def is_corruption(exc):
    cause = sqlite_cause(exc)
    code = getattr(cause, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (11, 26)  # SQLITE_CORRUPT, SQLITE_NOTADB
    # Python 3.10 이하의 시스템 Python은 SQLite 오류 코드를 노출하지 않는다.
    return isinstance(cause, sqlite3.Error) and str(cause) in (
        "database disk image is malformed", "file is not a database"
    )


@contextmanager
def lock_target_file(db, original):
    with db.open("r+b") as handle:
        # SQLite Unix VFS의 PENDING, RESERVED, SHARED 바이트 범위.
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 512, 0x40000000)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ValueError("대상 DB가 사용 중입니다 (database is locked).") from exc
            raise
        if not all(os.path.samestat(original, entry) for entry in (os.fstat(handle.fileno()), db.stat())):
            raise ValueError("복원 중 대상 DB 파일이 교체됐습니다.")
        yield


def inspect_target(db, original, work):
    if not sidecars(db):
        return
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as conn:
            check_integrity(conn, "대상 DB")
    except ValueError as exc:
        cause = sqlite_cause(exc)
        # 읽기 전용 연결에서 저널 복구가 필요하면 사본에서 복구·검사한다.
        if getattr(cause, "sqlite_errorcode", 0) & 0xFF != 8 and str(cause) != "attempt to write a readonly database":
            raise
        with lock_target_file(db, original):
            probe_dir = Path(work) / "probe"
            probe_dir.mkdir()
            for path in [db, *sidecars(db)]:
                shutil.copyfile(path, probe_dir / path.name)
        with closing(sqlite3.connect(probe_dir / db.name, timeout=0)) as conn:
            check_integrity(conn, "대상 DB")


def quarantine(db, original, error):
    with lock_target_file(db, original):
        prefix = time.strftime(".restore_corrupt_%Y%m%d_%H%M%S_")
        saved = Path(mkdtemp(prefix=prefix, dir=db.parent))
        print(f"⚠️  대상 DB 손상 ({error}). 격리 보관 경로: {saved}", file=sys.stderr)
        for path in [db, *sidecars(db)]:
            path.rename(saved / path.name)


def restore_existing(source, db, backup_dir):
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=rw", uri=True, timeout=0)) as current:
        # SQLite가 WAL을 체크포인트하고 사이드카를 정리한다. 사용 중이면 전환에 실패한다.
        if current.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise ValueError("대상 DB의 WAL 모드를 해제하지 못했습니다.")
        current.execute("PRAGMA locking_mode=EXCLUSIVE")
        current.execute("BEGIN EXCLUSIVE")
        current.commit()
        if current.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError("대상 DB의 journal mode가 변경됐습니다.")

        prefix = time.strftime("pre_restore_%Y%m%d_%H%M%S_")
        with TemporaryDirectory(prefix=prefix, dir=backup_dir) as work:
            snapshot = Path(work) / "snapshot.db"
            with closing(sqlite3.connect(snapshot)) as destination:
                current.backup(destination)
                check_integrity(destination, "대상 DB의 사전 백업")
            snapshot.chmod(0o600)
            saved = backup_dir / f"{Path(work).name}.db"
            os.link(snapshot, saved)
        print(f"현재 DB 백업: {saved.name}")

        # 롤백 저널로 전환한 뒤에도 남을 수 있는 사이드카를 배타 잠금 아래 정리한다.
        for suffix in ("-wal", "-shm"):
            Path(f"{db}{suffix}").unlink(missing_ok=True)
        try:
            source.backup(current)
            check_integrity(current, "복원된 DB")
        except (sqlite3.Error, ValueError) as exc:
            raise RuntimeError(f"대상 DB 복원 실패. 사전 백업: {saved}: {exc}") from exc


def restore(backup, backup_dir, db):
    if db.exists() and backup.samefile(db):
        raise ValueError("백업 파일과 대상 DB가 같습니다.")

    with TemporaryDirectory(prefix=".restore_", dir=db.parent) as work:
        staged = Path(work) / "restore.db"
        shutil.copyfile(backup, staged)
        verify_checksum(backup, staged)
        if not staged.stat().st_size:
            raise ValueError("선택한 백업 파일 integrity_check 실패: 빈 파일")
        with closing(sqlite3.connect(staged)) as source:
            check_integrity(source, "선택한 백업 파일")
            if source.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("복원 사본의 WAL 모드를 해제하지 못했습니다.")
            if db.exists():
                original = db.stat()
                try:
                    inspect_target(db, original, work)
                    restore_existing(source, db, backup_dir)
                    return
                except (sqlite3.Error, ValueError) as exc:
                    if not isinstance(exc, IntegrityError) and not is_corruption(exc):
                        raise
                    quarantine(db, original, exc)

        require_clean_sidecars(db)
        staged.chmod(0o600)
        os.link(staged, db)
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as restored:
            check_integrity(restored, "복원된 DB")


backup, backup_dir, db = map(Path, sys.argv[1:])
try:
    restore(backup, backup_dir, db.resolve())
except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
    sys.exit(f"❌ 복원 실패: {exc}")
print(f"✅ 복원 완료: {backup.name} → {db.name}")
PY
