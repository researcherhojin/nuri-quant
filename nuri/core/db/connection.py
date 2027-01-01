"""sqlite3 connection lifecycle — sole sqlite3 importer in the codebase.

PreToolUse hook (.claude/settings.json) blocks `import sqlite3` outside this
file. All other modules must use `query()` / `query_df()` / `upsert_*()` /
`get_db()` from `nuri.core.db` (the package facade re-exports these).

Schema migrations live in `nuri/core/db_migrations.py` (PR #553 P2 Stage 1).
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator, Optional

from nuri.core.db_migrations import _MIGRATIONS, _SCHEMA, _SCHEMA_VERSION_TABLE

# NURI_DB_PATH: 셸 스크립트(backup/health_check/state_replicator)가 이미 쓰는 관행을
# Python 코어에도 통일 (#1240 — e2e seed DB 가 첫 소비자). 미설정이면 기존 기본
# 경로 그대로라 프로덕션(launchd, env 미설정)은 무영향. import 시점 1회 해석 —
# 프로세스 수명 동안 DB 가 바뀌지 않는다는 기존 가정을 유지한다.
_ENV_DB = os.getenv("NURI_DB_PATH")
# Repo root: nuri/core/db/connection.py → parents[3] = repo root
DB_PATH = Path(_ENV_DB) if _ENV_DB else Path(__file__).parent.parent.parent.parent / "data" / "portfolio.db"

# DB 예외 타입 re-export — 호출자가 `import sqlite3` 없이 DB 오류를 잡게 한다.
# 이게 없으면 "DB 잠김/스키마 없음만 좁게 잡고 싶다"는 정당한 요구가 곧바로
# sole-importer 규칙 위반으로 이어진다 (certification.py 가 실제로 그랬다 — 연결은
# 안 열고 `except sqlite3.OperationalError` 하나 때문에 sqlite3 를 import 하고 있었다).
# 대안이 `except Exception` 이면 진짜 버그까지 삼키므로 더 나쁘다.
OperationalError = sqlite3.OperationalError
DatabaseError = sqlite3.DatabaseError


def _resolve_db_path(db_path: Optional[Path]) -> Path:
    """Lookup default DB_PATH from facade (nuri.core.db) so test monkeypatch
    on `nuri.core.db.DB_PATH` continues to work post-Stage-2 split.

    Tests do `monkeypatch.setattr(db_mod, "DB_PATH", tmp_path)`. Without this
    indirection, get_connection would use connection.py's local DB_PATH and
    bypass the patch. Cost: 1 attribute lookup per connection (~negligible).
    """
    if db_path is not None:
        return db_path
    from nuri.core import db as _facade

    return _facade.DB_PATH


def get_connection(db_path: Optional[Path] = None, readonly: bool = False) -> sqlite3.Connection:
    """DB 연결 반환. 기본은 WAL 모드 + foreign keys.

    `readonly=True` 는 **`mode=ro` URI 로 연다** (#1306, codex P2): 쓰기가 엔진
    수준에서 `OperationalError` 인 것에 더해, 파일 생성·journal 헤더 재작성·
    -wal/-shm 사이드카 생성이 **원천적으로 불가능**하다. writable 경로처럼 열고
    나중에 PRAGMA 만 걸면, WAL 이 아닌 사본을 향한 첫 "읽기 전용" 호출이 이미
    `journal_mode=WAL` 로 헤더를 고쳐 쓴 뒤다. mkdir 도 하지 않는다 — 없는 DB 는
    만들 게 아니라 정직하게 실패해야 한다. `query_only=ON` 은 이중 잠금.
    """
    path = _resolve_db_path(db_path)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def get_db(db_path: Optional[Path] = None, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    """DB 컨텍스트 매니저. 성공 시 자동 commit, 실패 시 rollback.

    Resolves `get_connection` via the facade module so test conftest
    `monkeypatch.setattr(db_mod, "get_connection", ...)` (e.g. tmpfs MEMORY
    journal patch in tests/conftest.py) is honored post-Stage-2 split —
    the conftest patch mirrors the `readonly` kwarg.

    `readonly=True` 계약은 `get_connection` 독스트링 참고 (#1306): mode=ro 라
    쓰기 거부는 물론 파일 생성/헤더 재작성 부수효과도 없다.

    Return annotation `Iterator[Connection]` is the canonical pyright pattern
    for `@contextmanager` — Pylance / pyright otherwise infer
    `Generator[Connection, Any, None]` and reject `with get_db()` usage with
    `__enter__/__exit__ unknown`. Caller can keep `with get_db() as conn:` as-is.
    """
    from nuri.core import db as _facade

    conn = _facade.get_connection(db_path, readonly=readonly)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[Path] = None) -> None:
    """전체 테이블 스키마 생성 + 증분 마이그레이션 적용."""
    with get_db(db_path) as conn:
        conn.executescript(_SCHEMA)
        conn.executescript(_SCHEMA_VERSION_TABLE)
        _apply_migrations(conn)


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """미적용 마이그레이션을 순서대로 실행."""
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_version").fetchall()}
    for version, desc, sql in _MIGRATIONS:
        if version not in applied:
            if version >= 80:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM schema_version WHERE version = ?", (version,)).fetchone():
                    conn.commit()
                    continue
                # executescript는 기존 트랜잭션을 커밋하므로 잠금 안에서 문장별로 실행한다.
                statement = ""
                for fragment in sql.split(";"):
                    statement += fragment + ";"
                    if sqlite3.complete_statement(statement):
                        conn.execute(statement)
                        statement = ""
                if statement.strip():
                    conn.execute(statement)
            else:
                conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_version (version, description) VALUES (?, ?) ON CONFLICT(version) DO NOTHING",
                (version, desc),
            )
            conn.commit()


@contextmanager
def restore_offline_backup(path: Path) -> Iterator[sqlite3.Connection]:
    """검증한 오프라인 단일 파일만 메모리로 복원한다."""
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Not a standalone backup")
    with (
        closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source,
        closing(sqlite3.connect(":memory:")) as restored,
    ):
        source.execute("PRAGMA query_only=ON")
        source.backup(restored)
        restored.execute("PRAGMA trusted_schema=OFF")
        restored.execute("PRAGMA temp_store=MEMORY")
        restored.execute("PRAGMA query_only=ON")
        if (
            restored.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or restored.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Invalid backup")
        yield restored
