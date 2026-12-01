"""Decision Intelligence (#178) writes — decisions / decision_evidence.

Read paths (`get_decisions`, `get_decision_with_evidence`) stay at facade root.

Note: this module's `upsert_decision` writes to the legacy `decisions` table
(#178 research-grade record). Phase 2 actor #8 production state machine writes
to `agent_decisions` via `execution_ops.log_decision` — distinct table, distinct
function, by design (see ARCHITECTURE.md "Three decision-related tables").
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .connection import get_db
from .provenance import code_rev, execution_config_sha_v1


def upsert_decision(data: dict, db_path: Optional[Path] = None) -> int:
    """의사결정 기록 멱등 삽입/갱신. UNIQUE(date, ticker) 기준.

    같은 날 같은 종목에 대해 재실행하면 최신 데이터로 UPDATE.
    Returns: decision id (신규 삽입 시 lastrowid, 기존 갱신 시 기존 id).

    `code_rev` · `execution_config_sha_v1` 은 호출자가 아니라 여기서 self-measured 로 붙인다
    (#1714, `decision_outcomes` 의 #1305 와 같은 규칙) — 호출자가 넘긴 값은 덮어쓴다. 같은 날
    재실행은 행 내용을 새로 계산하므로 지문도 그 실행의 것으로 바뀐다.
    """
    data = {**data, "code_rev": code_rev(), "execution_config_sha_v1": execution_config_sha_v1()}
    if data.get("action") == "UNKNOWN":
        data.setdefault("outcome", "untracked")
    with get_db(db_path) as conn:
        cols = ", ".join(data.keys())
        placeholders = ", ".join(f":{k}" for k in data.keys())
        # updated_at을 갱신하기 위해 ON CONFLICT 사용
        update_cols = [k for k in data.keys() if k not in ("date", "ticker")]
        on_conflict = ", ".join(f"{k} = :{k}" for k in update_cols)
        if "action" in data and "outcome" not in data:
            # 같은 날 판단이 복구된 행만 새로 추적한다. 이미 정산한 값은 보존한다.
            on_conflict += (
                ", outcome = CASE WHEN decisions.outcome = 'untracked' THEN 'pending' ELSE decisions.outcome END"
            )
        sql = f"""INSERT INTO decisions ({cols}) VALUES ({placeholders})
                  ON CONFLICT(date, ticker) DO UPDATE SET {on_conflict},
                  updated_at = datetime('now')"""
        cursor = conn.execute(sql, data)
        if cursor.lastrowid:
            return cursor.lastrowid
        # ON CONFLICT UPDATE → lastrowid가 0일 수 있음, 기존 id 조회
        row = conn.execute("SELECT id FROM decisions WHERE date = :date AND ticker = :ticker", data).fetchone()
        return row[0] if row else 0


def upsert_decision_evidence(decision_id: int, records: list[dict], db_path: Optional[Path] = None) -> int:
    """의사결정 증거 기록 멱등 삽입. UNIQUE(decision_id, source_type, source_key) 기준."""
    if not records:
        return 0
    with get_db(db_path) as conn:
        for rec in records:
            rec["decision_id"] = decision_id
            conn.execute(
                """INSERT INTO decision_evidence
                   (decision_id, source_type, source_key, action, confidence, detail)
                   VALUES (:decision_id, :source_type, :source_key, :action, :confidence, :detail)
                   ON CONFLICT(decision_id, source_type, source_key)
                   DO UPDATE SET action = :action, confidence = :confidence, detail = :detail""",
                rec,
            )
        return len(records)
