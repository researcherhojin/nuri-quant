"""Discord outbox 저장소. claimed는 네트워크 진입 전, sending은 발송 여부 미확정이다."""

from __future__ import annotations

import json
import logging
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

from .connection import get_db

logger = logging.getLogger(__name__)

_CHANNELS = ("brief", "ops", "incidents", "rollout", "agent_control", "agent_dev_log")
_PRIORITIES = ("high", "normal", "low")
_STATUSES = ("pending", "claimed", "sending", "sent", "failed", "dropped", "expired", "delivery_unknown")
CLAIM_LEASE_SECONDS = 300
MAX_OUTBOX_ATTEMPTS = 5


def stage_outbox(
    channel: str,
    payload: dict[str, Any],
    priority: str = "normal",
    dedupe_key: Optional[str] = None,
    scheduled_for: Optional[str] = None,
    actor_name: Optional[str] = None,
    run_id: Optional[str] = None,
    dedupe_strategy: str = "skip",
    db_path: Optional[Path] = None,
    *,
    expires_at: Optional[str] = None,
    dedupe_window_days: Optional[int] = None,
    retry_rejected: bool = False,
) -> Optional[int]:
    """Stage a digest item. SQLite timestamps without an offset denote UTC.

    Brief keys identify a dated event or decision across producer runs. Operational
    keys identify an occurrence within a run, or across runs when no run ID is set.
    A repeating incident may set its explicit cooldown; pending keys still coalesce.
    """
    if channel not in _CHANNELS:
        raise ValueError(f"channel must be {_CHANNELS}, got {channel!r}")
    if priority not in _PRIORITIES:
        raise ValueError(f"priority must be {_PRIORITIES}, got {priority!r}")
    if dedupe_strategy not in ("skip", "replace"):
        raise ValueError(f"dedupe_strategy must be skip|replace, got {dedupe_strategy!r}")
    if dedupe_window_days is not None and dedupe_window_days < 0:
        raise ValueError("dedupe_window_days must be non-negative")
    if expires_at is not None:
        instant = datetime.fromisoformat(expires_at)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=UTC)
        expires_at = instant.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")

    payload_json = json.dumps(payload, default=str)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if dedupe_key:
            window = None if dedupe_window_days is None else f"-{dedupe_window_days} days"
            existing = conn.execute(
                """SELECT id, status, attempt_count FROM discord_outbox
                    WHERE channel = ? AND dedupe_key = ?
                      AND (status = 'pending' OR ((channel = 'brief' OR run_id IS ?)
                           AND (? IS NULL OR created_at >= datetime('now', ?))))
                    ORDER BY CASE WHEN status IN ('delivery_unknown','sent','sending','claimed')
                                  THEN 0 ELSE 1 END, id DESC LIMIT 1""",
                (channel, dedupe_key, run_id, window, window),
            ).fetchone()
            if existing is not None:
                if retry_rejected and existing["status"] in ("failed", "dropped"):
                    conn.execute(
                        """UPDATE discord_outbox SET status='pending', payload_json=?, priority=?,
                                  scheduled_for=COALESCE(?, datetime('now')), expires_at=COALESCE(?, expires_at),
                                  last_error=NULL WHERE id=?""",
                        (payload_json, priority, scheduled_for, expires_at, existing["id"]),
                    )
                    return int(existing["id"])
                if dedupe_strategy == "skip" or existing["status"] != "pending" or existing["attempt_count"]:
                    return None
                conn.execute(
                    """UPDATE discord_outbox SET payload_json = ?, priority = ?,
                              scheduled_for = COALESCE(?, scheduled_for), expires_at = COALESCE(?, expires_at),
                              actor_name = COALESCE(?, actor_name), run_id = COALESCE(?, run_id)
                        WHERE id = ?""",
                    (payload_json, priority, scheduled_for, expires_at, actor_name, run_id, existing["id"]),
                )
                return int(existing["id"])
        cursor = conn.execute(
            """INSERT INTO discord_outbox (channel, payload_json, priority, dedupe_key,
                       scheduled_for, actor_name, run_id, expires_at)
               VALUES (?, ?, ?, ?, COALESCE(?, datetime('now')), ?, ?, ?)""",
            (channel, payload_json, priority, dedupe_key, scheduled_for, actor_name, run_id, expires_at),
        )
        return int(cursor.lastrowid or 0)


def claim_pending_outbox(
    channel: str,
    limit: int = 100,
    db_path: Optional[Path] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Expire overdue work, recover interrupted claims and claim one ordered batch."""
    if channel not in _CHANNELS:
        raise ValueError(f"channel must be {_CHANNELS}, got {channel!r}")
    if limit < 1:
        raise ValueError("limit must be positive")
    token = secrets.token_hex(16)
    lease_cutoff = f"-{CLAIM_LEASE_SECONDS} seconds"
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE discord_outbox SET status = 'expired', claim_token = NULL, claimed_at = NULL
                WHERE channel = ? AND status IN ('pending','failed','claimed') AND expires_at <= datetime('now')""",
            (channel,),
        )
        recovered = conn.execute(
            """UPDATE discord_outbox SET status='delivery_unknown', claim_token=NULL, claimed_at=NULL
                WHERE channel=? AND status='sending' AND claimed_at <= datetime('now', ?)""",
            (channel, lease_cutoff),
        ).rowcount
        conn.execute(
            """UPDATE discord_outbox SET status='pending', claim_token=NULL, claimed_at=NULL
                WHERE channel=? AND status='claimed' AND claimed_at <= datetime('now', ?)""",
            (channel, lease_cutoff),
        )
        candidates = conn.execute(
            """SELECT id, actor_name FROM discord_outbox AS candidate
                WHERE channel=? AND scheduled_for <= datetime('now')
                  AND (status='pending' OR (status='failed' AND
                       (SELECT COUNT(*) FROM discord_outbox_attempts
                         WHERE outbox_id=candidate.id AND outcome='failed') < ?))
                ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
                         scheduled_for, id LIMIT ?""",
            (channel, MAX_OUTBOX_ATTEMPTS, limit),
        ).fetchall()
        if channel == "brief":
            for index, row in enumerate(candidates):
                if row["actor_name"] == "alpha-report":
                    # 앞선 경보부터 보내고, 원장 영수증 차례에는 온전한 필드를 한 건에 배정한다.
                    candidates = candidates[: max(1, index)]
                    break
        conn.executemany(
            """UPDATE discord_outbox SET status='claimed', claim_token=?, claimed_at=datetime('now'),
                       attempt_count=attempt_count+1 WHERE id=?""",
            [(token, row["id"]) for row in candidates],
        )
        claimed = conn.execute(
            """SELECT id, channel, payload_json, priority, dedupe_key, scheduled_for, expires_at,
                      attempt_count, actor_name, run_id, created_at FROM discord_outbox
                WHERE channel=? AND status='claimed' AND claim_token=?
                ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, scheduled_for, id""",
            (channel, token),
        ).fetchall()
    if recovered:
        logger.warning("outbox delivery_unknown after lease expiry: channel=%s count=%d", channel, recovered)
    result = []
    for row in claimed:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json"))
        except json.JSONDecodeError:
            item["payload"] = {}
        result.append(item)
    return token, result


def begin_outbox_delivery(ids: list[int], claim_token: str, db_path: Optional[Path] = None) -> bool:
    """Acquire the network boundary once for every member of the rendered digest."""
    if not ids:
        return False
    marks = ",".join("?" for _ in ids)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = conn.execute("SELECT datetime('now')").fetchone()[0]
        eligible = conn.execute(
            f"""SELECT COUNT(*) FROM discord_outbox WHERE id IN ({marks}) AND status='claimed' AND claim_token=?
                   AND claimed_at > datetime(?, ?) AND (expires_at IS NULL OR expires_at > ?)""",
            (*ids, claim_token, now, f"-{CLAIM_LEASE_SECONDS} seconds", now),
        ).fetchone()[0]
        if eligible != len(ids):
            conn.execute(
                f"""UPDATE discord_outbox SET status=CASE WHEN expires_at <= ? THEN 'expired' ELSE 'pending' END,
                           claim_token=NULL, claimed_at=NULL WHERE id IN ({marks}) AND status='claimed' AND claim_token=?""",
                (now, *ids, claim_token),
            )
            return False
        conn.execute(
            f"UPDATE discord_outbox SET status='sending', claimed_at=? WHERE id IN ({marks}) AND claim_token=?",
            (now, *ids, claim_token),
        )
        return True


def _finish_outbox(ids: list[int], claim_token: str, status: str, db_path: Optional[Path]) -> int:
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    with get_db(db_path) as conn:
        cursor = conn.execute(
            f"""UPDATE discord_outbox SET status=?, claim_token=NULL, claimed_at=NULL,
                       sent_at=CASE WHEN ?='sent' THEN datetime('now') ELSE sent_at END,
                       last_error=CASE WHEN ?='sent' THEN NULL ELSE ? END
                WHERE id IN ({marks}) AND claim_token=? AND
                      (status='sending' OR (status='claimed' AND ? IN ('failed','dropped')))""",
            (status, status, status, status, *ids, claim_token, status),
        )
        return cursor.rowcount


def mark_outbox_sent(ids: list[int], claim_token: str, db_path: Optional[Path] = None) -> int:
    return _finish_outbox(ids, claim_token, "sent", db_path=db_path)


def mark_outbox_failed(
    ids: list[int], claim_token: str, error: str, drop: bool = False, db_path: Optional[Path] = None
) -> int:
    """Publisher established non-acceptance. Free-form transport errors can contain webhook credentials."""
    return _finish_outbox(ids, claim_token, "dropped" if drop else "failed", db_path=db_path)


def mark_outbox_uncertain(ids: list[int], claim_token: str, error: str, db_path: Optional[Path] = None) -> int:
    return _finish_outbox(ids, claim_token, "delivery_unknown", db_path=db_path)


def list_outbox_deliveries(
    *,
    outbox_id: Optional[int] = None,
    dedupe_key: Optional[str] = None,
    channel: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    db_path: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Read scalar delivery metadata and recorded attempts from the same SQLite snapshot."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if channel is not None and channel not in _CHANNELS:
        raise ValueError("invalid channel")
    if status is not None and status not in _STATUSES:
        raise ValueError("invalid status")
    filters = {"id": outbox_id, "dedupe_key": dedupe_key, "channel": channel, "status": status}
    active = {key: value for key, value in filters.items() if value is not None}
    where = " AND ".join(f"{key} = ?" for key in active) or "1"
    with get_db(db_path, readonly=True) as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            f"""SELECT id, channel, status, priority, created_at, scheduled_for, expires_at, sent_at, attempt_count
                  FROM discord_outbox WHERE {where} ORDER BY id DESC LIMIT ?""",
            (*active.values(), limit),
        ).fetchall()
        deliveries = {row["id"]: {**dict(row), "attempts": []} for row in rows}
        if deliveries:
            marks = ",".join("?" for _ in deliveries)
            for row in conn.execute(
                f"""SELECT outbox_id, attempt, claimed_at, started_at, finished_at, outcome FROM discord_outbox_attempts
                     WHERE outbox_id IN ({marks}) ORDER BY outbox_id, attempt""",
                tuple(deliveries),
            ):
                item = dict(row)
                deliveries[item.pop("outbox_id")]["attempts"].append(item)
    return list(deliveries.values())


def outbox_health(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Watchdog metrics — channel × status 별 count + oldest pending age.

    Returns:
        {
          'by_channel': {channel: {status: count, ...}, ...},
          'oldest_pending_age_seconds': int (across all channels) or None,
          'oldest_pending_channel': str or None,
        }
    """
    with get_db(db_path) as conn:
        rows = conn.execute(
            """SELECT channel, status, COUNT(*) AS n
                 FROM discord_outbox
                GROUP BY channel, status"""
        ).fetchall()
        by_channel: dict[str, dict[str, int]] = {c: {} for c in _CHANNELS}
        for r in rows:
            by_channel[r["channel"]][r["status"]] = int(r["n"])

        oldest = conn.execute(
            """SELECT channel,
                      CAST((julianday('now') - julianday(scheduled_for)) * 86400 AS INTEGER) AS age_s
                 FROM discord_outbox
                WHERE status = 'pending'
                ORDER BY scheduled_for ASC
                LIMIT 1"""
        ).fetchone()

    return {
        "by_channel": by_channel,
        "oldest_pending_age_seconds": int(oldest["age_s"]) if oldest else None,
        "oldest_pending_channel": oldest["channel"] if oldest else None,
    }
