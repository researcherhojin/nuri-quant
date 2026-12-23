#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════
# Nuri-Quant DB 복원 — 백업에서 portfolio.db 복원
#
# 사용법:
#   bash scripts/db/restore.sh                    # 최신 백업 복원
#   bash scripts/db/restore.sh portfolio_20260330_120000.db  # 특정 백업 복원
#   NURI_DB_PATH=data/other.db bash scripts/db/restore.sh    # 저장소 루트 기준
# 복원 전에 대상 DB를 사용하는 서비스를 모두 중지한다.
# cspell:words shutil fetchall lexists samefile copyfile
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
import hashlib
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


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


def check_integrity(conn):
    try:
        if conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]:
            return
    except sqlite3.Error as exc:
        raise ValueError(f"integrity_check 실패: {exc}") from exc
    raise ValueError("integrity_check 실패")


def require_clean_sidecars(db):
    if any(os.path.lexists(f"{db}{suffix}") for suffix in ("-wal", "-shm")):
        raise ValueError("대상 DB의 WAL/SHM 파일이 남아 있습니다. DB와 함께 보존하고 상태를 점검하세요.")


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
                check_integrity(destination)
            snapshot.chmod(0o600)
            saved = backup_dir / f"{Path(work).name}.db"
            os.link(snapshot, saved)
        print(f"현재 DB 백업: {saved.name}")

        # 롤백 저널로 전환한 뒤에도 남을 수 있는 사이드카를 배타 잠금 아래 정리한다.
        for suffix in ("-wal", "-shm"):
            Path(f"{db}{suffix}").unlink(missing_ok=True)
        source.backup(current)
        check_integrity(current)


def restore(backup, backup_dir, db):
    if db.exists() and backup.samefile(db):
        raise ValueError("백업 파일과 대상 DB가 같습니다.")

    with TemporaryDirectory(prefix=".restore_", dir=db.parent) as work:
        staged = Path(work) / "restore.db"
        shutil.copyfile(backup, staged)
        verify_checksum(backup, staged)
        if not staged.stat().st_size:
            raise ValueError("integrity_check 실패: 빈 백업 파일")
        with closing(sqlite3.connect(staged)) as source:
            check_integrity(source)
            if source.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("복원 사본의 WAL 모드를 해제하지 못했습니다.")
            if db.exists():
                restore_existing(source, db, backup_dir)
                return

        require_clean_sidecars(db)
        staged.chmod(0o600)
        os.link(staged, db)


backup, backup_dir, db = map(Path, sys.argv[1:])
try:
    restore(backup, backup_dir, db.resolve())
except (OSError, sqlite3.Error, ValueError) as exc:
    sys.exit(f"❌ 복원 실패: {exc}")
print(f"✅ 복원 완료: {backup.name} → {db.name}")
PY
