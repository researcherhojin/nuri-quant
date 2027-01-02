"""SREIncidentAgent — Layer A actor (#529 Phase 2 — canonical #14).

운영 인프라 이상 자동 탐지 + 영구 incident ledger 기록 + Discord alert routing.

Layer A 설계 (Codex Round 5):
- 100% rule-based — threshold 비교 (LLM 추론 X)
- ZERO LLM
- 모든 detector 는 결정적 (DB 조회 + 파일 검사 + git log)
- 모든 incident → audit_ledger + incidents 테이블 영구 기록

Detector:
    1. orphan_run         — agent_run_ledger started + finished_at IS NULL + >1h
                            warning (1h+) / critical (3h+)
    2. disk_full          — shutil.disk_usage() percent_used > 80 (warn) / > 90 (crit)
    3. db_lock            — SELECT 1 FROM agent_audit_ledger 시도 → exception → critical
    4. scheduler_heartbeat— data/.scheduler_heartbeat mtime 미존재 시 skip,
                            > 30분 (warn) / > 1h (crit)
    5. actor_failure_streak— actor_name 별 마지막 N run 모두 'failed':
                            3회 (warn) / 5회 (crit)
    6. data_freshness_critical — check_all_freshness() FAIL 개수:
                            ≥1 (warn) / ≥3 (crit)
    7. signal_evaluation_stale — pipeline_events 'signal_evaluation_run'
                            heartbeat 공백 영업일 (#825): ≥2 (warn) / ≥4 (crit)
    9. schema_version_drift — DB schema_version < 코드 _MIGRATIONS 최신본 (#939)
   10. required_table_missing — #529 Phase 1+2 필수 테이블 누락 (#939)
   11. writer_role       — writer actor 가 primary(Mac mini) 밖에서 실행 (#939)
    8. alpha_report_stale — pipeline_events 'alpha_report_run' 의 **마지막 성공
                            stage** 공백 (#894): ≥35일 (warn). heartbeat 공백이
                            아니라 성공 공백 — cron 이 매일이라 role 누락 상태도
                            heartbeat 는 계속 찍힌다.
   12. frontend_build_stale — 프로덕션(primary) 프론트 빌드가 코드보다 낡음 (#1463):
                            `.next.failed` 마커(빌드 실패, 같은 커밋 재시도 없음) /
                            `.next.restart_pending` 마커가 1h 넘게 잔존(재기동 실패) /
                            빌드보다 새로운 frontend/ 커밋이 1h 넘게 미빌드. warning.

   13. replica_stale — 원격 복제 성공 후 48시간 초과
   14. local_backup_stale — 정상 로컬 백업 부재 또는 3시간 초과

Idempotent semantics:
- 동일 (incident_type, target) 의 open incident 는 단일 row → log_incident() 가
  재호출 시 last_detected_at 만 update (UNIQUE constraint).
- Discord re-publish 차단: 기존 incident 가 update 된 경우 publish 안 함
  (신규 INSERT 일 때만 publish — log_incident return id 와 새로 만들어진 id 비교).

Discord routing:
- critical → INCIDENTS 채널 (RED, operator urgent)
- warning  → OPS 채널 (AMBER)
- info     → publish 안 함 (audit only)
"""

from __future__ import annotations

import json
import logging
import shutil
import socket
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from nuri.agents.base import REGISTRY, Actor, ActorResult, Layer, Outcome, RunContext
from nuri.core.db import (
    acknowledge_incident as db_acknowledge_incident,
)
from nuri.core.db import (
    log_incident,
    query,
)
from nuri.core.db import (
    resolve_incident as db_resolve_incident,
)
from nuri.core.timezone import kst_now, to_kst

logger = logging.getLogger(__name__)

# ─── 임계값 (config 가능 — 추후 rules.yaml 이관) ──────────
ORPHAN_WARN_HOURS = 1.0
ORPHAN_CRIT_HOURS = 3.0
DISK_WARN_PCT = 80.0
DISK_CRIT_PCT = 90.0
SCHEDULER_WARN_MIN = 30.0
SCHEDULER_CRIT_MIN = 60.0
FAILURE_STREAK_WARN = 3
FAILURE_STREAK_CRIT = 5
FRESHNESS_FAIL_WARN = 1
FRESHNESS_FAIL_CRIT = 3
# 시그널 평가 heartbeat 공백 (#825) — 영업일 단위 (KST 화~토, technical cron '0 7 * * 2-6')
SIGNAL_EVAL_WARN_DAYS = 2
SIGNAL_EVAL_CRIT_DAYS = 4

# 자동 해소 grace (#944) — 마지막 감지가 이보다 최근이면 닫지 않는다. 스캔 주기가
# 1시간(launchd StartInterval 3600)이므로 3h = 연속 3회 미감지에 해당한다.
AUTO_RESOLVE_GRACE_HOURS = 3.0

# #529 Phase 1+2 이후 반드시 존재해야 하는 테이블. `health_check.sh` 에서 이식했다 (#939) —
# 그쪽은 알림 경로가 없어 로그로만 남았고, 그 로그를 읽는 코드는 없었다.
REQUIRED_TABLES: tuple[str, ...] = (
    "agent_audit_ledger",
    "feature_flags",
    "agent_run_ledger",
    "agent_messages",
    "walkforward_runs",
    "regime_posteriors",
    "hypotheses",
    "causal_audits",
    "agent_decisions",
    "decision_outcomes",
    "execution_blocks",
    "incidents",
    "dr_replicas",
    "collector_runs",
    "drift_alerts",
    "foundation_benchmarks",
)


def _machine_role() -> str:
    """hostname → 'primary' | 'replica' | 'unknown' (단일 writer 불변식 판정)."""
    host = socket.gethostname().split(".")[0].lower()
    if "macmini" in host:
        return "primary"
    if "macbook" in host or "mbp" in host:
        return "replica"
    return "unknown"


# detector → 그 detector 가 낼 수 있는 incident_type. 자동 해소가 **죽은 detector 의
# 침묵을 '해소됨' 으로 오독하지 않도록** 쓰인다. 새 detector 를 추가하면 여기도 등록할 것
# — 누락 시 그 타입은 detector 가 죽어도 닫혀버린다 (test_every_detector_is_mapped 가 강제).
_DETECTOR_INCIDENT_TYPES: dict[str, tuple[str, ...]] = {
    "_detect_schema_version_drift": ("schema_version_drift",),
    "_detect_required_tables_missing": ("required_table_missing",),
    "_detect_writer_role": ("writer_role",),
    "_detect_orphan_runs": ("orphan_run",),
    "_detect_disk_full": ("disk_full",),
    "_detect_db_lock": ("db_lock",),
    "_detect_scheduler_heartbeat": ("scheduler_heartbeat",),
    "_detect_actor_failure_streak": ("actor_failure_streak",),
    "_detect_data_freshness_critical": ("data_freshness_critical",),
    "_detect_signal_evaluation_stale": ("signal_evaluation_stale",),
    "_detect_alpha_report_stale": ("alpha_report_stale",),
    "_detect_frontend_build_stale": ("frontend_build_stale",),
    "_detect_replica_stale": ("replica_stale",),
    "_detect_local_backup_stale": ("local_backup_stale",),
}
# 당일은 이 시각(KST) 이후부터 미실행으로 계상 — 07:00 cron 전 새벽 scan false positive 방지
SIGNAL_EVAL_GRACE_HOUR = 12
# 평가 예정 요일 (Mon=0 기준 화~토 — 미국 거래일 마감 다음 날 아침 KST)
SIGNAL_EVAL_WEEKDAYS = (1, 2, 3, 4, 5)
# §3.11 월간 alpha 리포트 미발화 임계 (#894). 월 1회 발화라 한 달(31일)로는
# 정상 주기와 구분이 안 된다 — 한 주기를 통째로 놓친 게 확실해지는 35일.
# pipeline_events 는 append-only 라 지워지지 않으므로 (scripts/db/maintenance.py, #1786) 이 창은 안전하다.
ALPHA_REPORT_STALE_DAYS = 35

HEARTBEAT_PATH = Path(__file__).resolve().parents[3] / "data" / ".scheduler_heartbeat"

# 프로덕션 프론트 빌드 드리프트 (#1463). autopull 이 5분마다 build_frontend.sh 를 부르므로
# 한 주기 안의 드리프트는 정상이다 — 12 주기(1h)를 넘긴 것만 사고로 친다. 마커 파일은
# scripts/deploy/build_frontend.sh 가 쓴다(그쪽 헤더가 계약의 정본).
REPO_ROOT = Path(__file__).resolve().parents[3]
FRONTEND_DIR = REPO_ROOT / "frontend"
# DR 복제 성공 마커 (`scripts/deploy/state_replicator.sh` primary 가 쓴다 — 그쪽 헤더가 계약의
# 정본). 푸시는 시간당이지만 임계는 48h 다: 수신측이 **노트북**이라 밤새·주말 닫혀 있는 게
# 정상이고, 몇 시간으로 잡으면 상시 발화해 무시당하는 게이트가 된다. 2026-09-12 사고는
# 9 일(216 주기) 침묵이었으므로 48h 로도 같은 사고를 이틀 안에 잡는다.
REPLICA_STALE_HOURS = 48
# 매시 백업 한 번 누락과 원격 대기 최대 52분을 허용한다. 매시 점검으로 4시간 안에 감지한다.
LOCAL_BACKUP_STALE_HOURS = 3
FRONTEND_BUILD_STALE_MIN = 60
FRONTEND_GIT_TIMEOUT_SEC = 10


@REGISTRY.register
class SREIncidentAgent(Actor):
    """Operational incident detection + lifecycle management — Layer A.

    Actions (input_data['action']):
        scan        — 12 detector 모두 실행 → log_incident + Discord publish.
        acknowledge — incident_id 사용자 확인 (audit-only).
        resolve     — incident_id 종료 (status='resolved').
        list_open   — open incident 목록 (severity 필터 optional).

    Outcome 매핑 (Codex Round 5 Layer A):
        scan        — 항상 PASS (탐지 자체는 성공). critical 발견되어도 PASS
                       (log + alert 가 의미 있는 record).
        acknowledge — PASS / BLOCK (incident 미존재).
        resolve     — PASS / BLOCK (incident 미존재).
        list_open   — PASS.
        invalid     — BLOCK.
    """

    name = "sre-incident-agent"
    version = "0.1.0"
    layer = Layer.A

    VALID_ACTIONS: tuple[str, ...] = ("scan", "acknowledge", "resolve", "list_open")

    def execute(self, input_data: dict[str, Any], ctx: RunContext) -> ActorResult:
        action = input_data.get("action")
        if action not in self.VALID_ACTIONS:
            return ActorResult(
                output={"error": f"invalid action {action!r}, expected {self.VALID_ACTIONS}"},
                outcome=Outcome.BLOCK,
                input_summary=f"action={action}",
            )

        if action == "scan":
            return self._scan(input_data, ctx)
        if action == "acknowledge":
            return self._acknowledge(input_data)
        if action == "resolve":
            return self._resolve(input_data)
        return self._list_open(input_data)

    # ─── scan ────────────────────────────────────────────────

    def _scan(self, input_data: dict[str, Any], ctx: RunContext) -> ActorResult:
        """12 detector 실행 → 발견된 incident 목록 반환 + 조건 해소분 자동 종료."""
        detected: list[dict[str, Any]] = []

        failed_detectors: set[str] = set()

        for detector in (
            self._detect_schema_version_drift,
            self._detect_required_tables_missing,
            self._detect_writer_role,
            self._detect_orphan_runs,
            self._detect_disk_full,
            self._detect_db_lock,
            self._detect_scheduler_heartbeat,
            self._detect_actor_failure_streak,
            self._detect_data_freshness_critical,
            self._detect_signal_evaluation_stale,
            self._detect_alpha_report_stale,
            self._detect_frontend_build_stale,
            self._detect_replica_stale,
            self._detect_local_backup_stale,
        ):
            try:
                detected.extend(detector(ctx))
            except Exception as exc:  # noqa: BLE001 — detector 실패는 다른 detector 진행
                failed_detectors.add(detector.__name__)
                detected.append(self._record_scan_failure(detector.__name__, str(exc), ctx))

        auto_resolved, resolve_errors = self._auto_resolve(detected, failed_detectors)
        if resolve_errors:
            # 원장 정리 실패도 사고다 — output JSON 에만 두면 읽는 사람이 없다 (#1467, #1466 의 잔여).
            detected.append(
                self._record_scan_failure(
                    "_auto_resolve", "; ".join(str(e.get("error")) for e in resolve_errors)[:200], ctx
                )
            )

        # 요약 (severity 분포)
        severity_counts = {"critical": 0, "warning": 0, "info": 0}
        for inc in detected:
            severity_counts[inc.get("severity", "info")] = severity_counts.get(inc.get("severity", "info"), 0) + 1

        return ActorResult(
            output={
                "incidents": detected,
                "auto_resolved": auto_resolved,
                "resolve_errors": resolve_errors,
                "summary": {
                    "total": len(detected),
                    "auto_resolved": len(auto_resolved),
                    "resolve_errors": len(resolve_errors),
                    **severity_counts,
                },
            },
            outcome=Outcome.PASS,
            sample_n=len(detected),
            input_summary=(
                f"scan → {len(detected)} incidents "
                f"(crit={severity_counts['critical']}, warn={severity_counts['warning']}, "
                f"auto-resolved={len(auto_resolved)})"
            ),
        )

    def _record_scan_failure(self, target: str, error: str, ctx: RunContext) -> dict[str, Any]:
        """감시 자체의 실패(detector 예외 · 원장 정리 실패)를 **실제 인시던트**로 남긴다 (#1467).

        예전에는 output 에만 합성 항목(`is_new=False`)을 넣어 DB 미기록·미발행이었다 — 감시가
        죽어도 아무도 모르는 형태고, #1466 이 정확히 그 침묵 속에서 38시간을 갔다. 실제 row 로
        기록하면 dedupe(재발화 억제)·`_auto_resolve`(복구 시 종료)·Discord(warning → #ops)가
        모두 기존 경로로 따라온다. 기록 자체가 실패하면(DB 가 진짜 죽음) 합성 항목으로 후퇴한다
        — 감시 실패를 적는 코드가 스캔을 죽이면 안 된다.
        """
        evidence = {"error": error[:200], "detector_error": error[:200]}
        try:
            return self._record_incident(
                incident_type="scan_failure",  # 감시 자체의 실패 — db_lock 과 분리 (#1473)
                severity="warning",
                target=target,
                evidence=evidence,
                ctx=ctx,
            )
        except Exception as exc:  # noqa: BLE001 — 기록 실패는 output 에라도 남긴다
            logger.warning("scan failure for %s could not be recorded: %s", target, exc)
            return {
                "incident_type": "scan_failure",
                "severity": "warning",
                "target": target,
                "evidence": {**evidence, "record_error": str(exc)[:200]},
                "is_new": False,
            }

    # ─── auto-resolve ────────────────────────────────────────

    def _auto_resolve(
        self, detected: list[dict[str, Any]], failed_detectors: set[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """이번 스캔에서 감지되지 않은 open incident 를 닫는다 (#944). 반환: (닫은 것, 실패한 것).

        행 하나의 resolve 실패가 스캔을 죽이면 안 된다 — 원장 정리는 감시 본업이 아니다
        (#1466: UNIQUE 충돌 한 줄이 38시간 동안 detector 11개를 전부 멈췄다. #894 와 같은 유형).
        실패는 삼키지 않고 `resolve_errors` 로 output 에 남긴다.

        열기만 하고 닫지 않으면 두 가지가 망가진다. open 목록이 단조 증가해
        "지금 무엇이 고장인가" 를 답하지 못하게 되고, 더 나쁘게는 dedupe 가
        `UNIQUE(incident_type, target, status='open')` 이라 **닫히지 않은 incident 가
        같은 target 의 재발화를 계속 흡수해** 재발 알림이 영영 안 나간다.

        안전 장치 둘:
          1. **detector 가 죽었으면 그 타입은 건드리지 않는다.** 안 보이는 것과
             사라진 것은 다르다 — 고장난 detector 가 진짜 incident 를 닫아버리면
             감시 자체가 거짓말이 된다.
          2. **grace 기간** — 마지막 감지가 `AUTO_RESOLVE_GRACE_HOURS` 보다 최근이면
             닫지 않는다. 간헐 조건이 매 스캔 열고 닫으며 알림 폭풍을 내는 걸 막는다.
             (`last_detected_at` 은 재감지마다 갱신되므로 별도 상태가 필요 없다.)
        """
        blocked_types = {t for name in failed_detectors for t in _DETECTOR_INCIDENT_TYPES.get(name, ())}
        still_open = {(d["incident_type"], d["target"]) for d in detected}

        resolved: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        # 후보 조회도 감시 본업 밖이다 — 이 읽기가 죽으면 detector 12개의 결과가 통째로 버려진다.
        try:
            rows = query(
                """SELECT incident_id, incident_type, target, last_detected_at
                     FROM incidents
                    WHERE status IN ('open', 'acknowledged')
                      AND datetime(last_detected_at) < datetime('now', ?)""",
                (f"-{int(AUTO_RESOLVE_GRACE_HOURS * 60)} minutes",),
            )
        except Exception as exc:  # noqa: BLE001 — 원장 조회 실패가 감시를 멈추면 안 된다
            logger.warning("auto-resolve candidate query failed: %s", exc)
            errors.append({"incident_id": None, "incident_type": None, "target": None, "error": str(exc)[:200]})
            return resolved, errors
        for raw in rows:
            r = dict(raw)
            if (r["incident_type"], r["target"]) in still_open:
                continue
            # scan_failure 는 여기 안 걸린다 — detector 가 *내는* 타입이 아니라 detector 의 실패
            # 기록이라 `_DETECTOR_INCIDENT_TYPES` 에 없다. 죽은 detector 의 row 는 still_open 에
            # 있어 위에서 걸러지고, 복구된 detector 의 row 는 다른 detector(예: _detect_db_lock)가
            # 아직 죽어 있어도 닫힌다. db_lock 을 같이 쓰던 #1467 에서는 그게 막혔다 (#1473).
            if r["incident_type"] in blocked_types:
                continue  # detector 가 죽어서 안 보이는 것일 수 있다
            try:
                ok = db_resolve_incident(r["incident_id"])
            except Exception as exc:  # noqa: BLE001 — 원장 정리 실패가 감시를 멈추면 안 된다
                logger.warning("auto-resolve failed for incident %s: %s", r["incident_id"], exc)
                errors.append(
                    {
                        "incident_id": r["incident_id"],
                        "incident_type": r["incident_type"],
                        "target": r["target"],
                        "error": str(exc)[:200],
                    }
                )
                continue
            if ok:
                resolved.append(
                    {
                        "incident_id": r["incident_id"],
                        "incident_type": r["incident_type"],
                        "target": r["target"],
                        "last_detected_at": r["last_detected_at"],
                    }
                )
        return resolved, errors

    # ─── 8 detectors ─────────────────────────────────────────

    def _detect_schema_version_drift(self, ctx: RunContext) -> list[dict[str, Any]]:
        """DB schema_version 이 코드의 마이그레이션 최신본보다 낮은가 (#939).

        기대값을 상수로 박지 않고 `_MIGRATIONS` 에서 도출한다 — 코드는 배포됐는데
        마이그레이션이 안 돈 상태를 잡는 게 목적이라, 기대값은 **코드가 정의**해야 한다.
        (`health_check.sh` 는 `>= 40` 하드코딩이라 41~49 누락을 못 잡았다.)
        """
        from nuri.core.db_migrations import _MIGRATIONS

        expected = max(v for v, _, _ in _MIGRATIONS)
        # `get_schema_version()` 대신 `query()` — 다른 detector 와 같은 경로를 타야
        # db_path 주입(테스트 격리)이 먹는다. 직접 호출하면 기본 DB 를 읽어버린다.
        rows = query("SELECT MAX(version) AS v FROM schema_version")
        actual = int(dict(rows[0])["v"] or 0) if rows else 0
        if actual >= expected:
            return []
        return [
            self._record_incident(
                incident_type="schema_version_drift",
                severity="critical",
                target="db_schema",
                evidence={
                    "actual_version": actual,
                    "expected_version": expected,
                    "missing_migrations": expected - actual,
                    "hint": "배포는 됐으나 마이그레이션 미적용 — init_db() 또는 배포 절차 확인",
                },
                ctx=ctx,
            )
        ]

    def _detect_required_tables_missing(self, ctx: RunContext) -> list[dict[str, Any]]:
        """#529 Phase 1+2 필수 테이블 존재 확인 (#939)."""
        rows = query("SELECT name FROM sqlite_master WHERE type = 'table'")
        present = {dict(r)["name"] for r in rows}
        missing = [t for t in REQUIRED_TABLES if t not in present]
        if not missing:
            return []
        return [
            self._record_incident(
                incident_type="required_table_missing",
                severity="critical",
                target="db_schema",
                evidence={"missing": missing, "required_count": len(REQUIRED_TABLES)},
                ctx=ctx,
            )
        ]

    def _detect_writer_role(self, ctx: RunContext) -> list[dict[str, Any]]:
        """단일 writer 불변식 — 이 액터는 쓰기를 하므로 primary 에서만 돌아야 한다 (#939).

        Mac mini = sole writer, MBP = read replica (`nuri/agents/__init__.py`).
        replica/unknown 에서 도는 걸 알아채지 못하면 두 원장이 갈라지고, §3.11 은
        "원장은 production DB 단일" 위에 서 있다.
        """
        role = _machine_role()
        if role == "primary":
            return []
        return [
            self._record_incident(
                incident_type="writer_role",
                severity="warning",
                target=f"machine:{role}",
                evidence={
                    "role": role,
                    "hostname_matched": role != "unknown",
                    "hint": "writer actor 는 Mac mini(primary)에서만 실행 — 원장 분기 위험",
                },
                ctx=ctx,
            )
        ]

    def _detect_orphan_runs(self, ctx: RunContext) -> list[dict[str, Any]]:
        """agent_run_ledger 에서 started + finished_at NULL + age 검사."""
        rows = query(
            """SELECT actor_name, run_id, started_at,
                      (julianday('now') - julianday(started_at)) * 24.0 AS age_hours
               FROM agent_run_ledger
               WHERE status = 'started' AND finished_at IS NULL
                 AND datetime(started_at) < datetime('now', ?)
               ORDER BY started_at ASC""",
            (f"-{int(ORPHAN_WARN_HOURS * 60)} minutes",),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            age = float(row["age_hours"] or 0.0)
            severity = "critical" if age >= ORPHAN_CRIT_HOURS else "warning"
            evidence = {
                "run_id": row["run_id"],
                "started_at": row["started_at"],
                "age_hours": round(age, 2),
                "warn_threshold_hours": ORPHAN_WARN_HOURS,
                "critical_threshold_hours": ORPHAN_CRIT_HOURS,
            }
            out.append(
                self._record_incident(
                    incident_type="orphan_run",
                    severity=severity,
                    target=str(row["actor_name"]),
                    evidence=evidence,
                    ctx=ctx,
                )
            )
        return out

    def _detect_disk_full(self, ctx: RunContext) -> list[dict[str, Any]]:
        """shutil.disk_usage('.') 기반 디스크 사용률."""
        usage = shutil.disk_usage(".")
        if usage.total <= 0:
            return []
        percent_used = (usage.used / usage.total) * 100.0
        if percent_used <= DISK_WARN_PCT:
            return []
        severity = "critical" if percent_used > DISK_CRIT_PCT else "warning"
        evidence = {
            "percent_used": round(percent_used, 2),
            "total_gb": round(usage.total / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
            "warn_threshold_pct": DISK_WARN_PCT,
            "critical_threshold_pct": DISK_CRIT_PCT,
        }
        return [
            self._record_incident(
                incident_type="disk_full",
                severity=severity,
                target="disk",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    def _detect_db_lock(self, ctx: RunContext) -> list[dict[str, Any]]:
        """간단한 SELECT 1 시도 — exception 발생 시 db_lock incident."""
        try:
            query("SELECT 1 FROM agent_audit_ledger LIMIT 1")
        except Exception as exc:  # noqa: BLE001
            evidence = {"error": str(exc)[:300]}
            return [
                self._record_incident(
                    incident_type="db_lock",
                    severity="critical",
                    target="db",
                    evidence=evidence,
                    ctx=ctx,
                )
            ]
        return []

    def _detect_scheduler_heartbeat(self, ctx: RunContext) -> list[dict[str, Any]]:
        """data/.scheduler_heartbeat mtime 검사. 파일 미존재 시 skip (info-only — 미배포 환경)."""
        try:
            mtime = HEARTBEAT_PATH.stat().st_mtime
        except OSError:
            return []
        # mtime 검사 — KST 무관하게 epoch delta 사용 (kst_now 가 아닌 time.time 활용:
        # 파일시스템 mtime 도 epoch 단위라 변환 비용 없음).
        import time as _time

        age_minutes = (_time.time() - mtime) / 60.0
        if age_minutes <= SCHEDULER_WARN_MIN:
            return []
        severity = "critical" if age_minutes >= SCHEDULER_CRIT_MIN else "warning"
        evidence = {
            "heartbeat_path": str(HEARTBEAT_PATH),
            "age_minutes": round(age_minutes, 2),
            "warn_threshold_min": SCHEDULER_WARN_MIN,
            "critical_threshold_min": SCHEDULER_CRIT_MIN,
        }
        return [
            self._record_incident(
                incident_type="scheduler_heartbeat",
                severity=severity,
                target="scheduler",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    def _detect_actor_failure_streak(self, ctx: RunContext) -> list[dict[str, Any]]:
        """actor_name 별 마지막 N run status 가 모두 'failed' 인지."""
        actors_rows = query(
            """SELECT DISTINCT actor_name FROM agent_run_ledger
               WHERE status IN ('finished','failed')"""
        )
        out: list[dict[str, Any]] = []
        for actor_row in actors_rows:
            actor_name = actor_row["actor_name"]
            recent = query(
                """SELECT status FROM agent_run_ledger
                   WHERE actor_name = ? AND status IN ('finished','failed')
                   ORDER BY started_at DESC
                   LIMIT ?""",
                (actor_name, FAILURE_STREAK_CRIT),
            )
            statuses = [r["status"] for r in recent]
            if len(statuses) < FAILURE_STREAK_WARN:
                continue
            # 마지막 FAILURE_STREAK_CRIT 모두 failed → critical
            if len(statuses) >= FAILURE_STREAK_CRIT and all(s == "failed" for s in statuses):
                severity = "critical"
                streak = FAILURE_STREAK_CRIT
            elif len(statuses) >= FAILURE_STREAK_WARN and all(s == "failed" for s in statuses[:FAILURE_STREAK_WARN]):
                severity = "warning"
                streak = FAILURE_STREAK_WARN
            else:
                continue
            evidence = {
                "actor_name": actor_name,
                "consecutive_failures": streak,
                "warn_threshold": FAILURE_STREAK_WARN,
                "critical_threshold": FAILURE_STREAK_CRIT,
            }
            out.append(
                self._record_incident(
                    incident_type="actor_failure_streak",
                    severity=severity,
                    target=str(actor_name),
                    evidence=evidence,
                    ctx=ctx,
                )
            )
        return out

    def _detect_data_freshness_critical(self, ctx: RunContext) -> list[dict[str, Any]]:
        """nuri.core.freshness.check_all_freshness() 결과 중 FAIL 개수."""
        from nuri.core.freshness import check_all_freshness

        results = check_all_freshness()
        fails = [r for r in results if r.get("status") == "FAIL"]
        n_fails = len(fails)
        if n_fails < FRESHNESS_FAIL_WARN:
            return []
        severity = "critical" if n_fails >= FRESHNESS_FAIL_CRIT else "warning"
        evidence = {
            "fail_count": n_fails,
            "fail_keys": [r.get("key") for r in fails],
            "warn_threshold": FRESHNESS_FAIL_WARN,
            "critical_threshold": FRESHNESS_FAIL_CRIT,
        }
        return [
            self._record_incident(
                incident_type="data_freshness_critical",
                severity=severity,
                target="freshness",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    def _detect_signal_evaluation_stale(self, ctx: RunContext) -> list[dict[str, Any]]:
        """pipeline_events 'signal_evaluation_run' heartbeat 공백 검사 (#825).

        signals 테이블은 발화(계산) 행만 저장 → 무기록이 '조건 미충족(정상)'인지
        '평가 미실행(고장)'인지 구분 불가 (#734 silent outage 계열). technical
        collector 가 평가마다 heartbeat 1행 (fired_count=0 포함) 을 남기고,
        여기서 공백 영업일(KST 화~토) 수를 센다.

        heartbeat 행이 전무하면 skip (미배포/신규 DB — scheduler_heartbeat 와 동일).
        """
        rows = query(
            """SELECT MAX(timestamp) AS last_run FROM pipeline_events
               WHERE event_type = 'signal_evaluation_run'"""
        )
        last_run = rows[0]["last_run"] if rows else None
        if not last_run:
            return []
        missed = _missed_eval_days(str(last_run), kst_now())
        if missed < SIGNAL_EVAL_WARN_DAYS:
            return []
        severity = "critical" if missed >= SIGNAL_EVAL_CRIT_DAYS else "warning"
        evidence = {
            "last_evaluated_at_utc": str(last_run),
            "missed_eval_days": missed,
            "warn_threshold_days": SIGNAL_EVAL_WARN_DAYS,
            "critical_threshold_days": SIGNAL_EVAL_CRIT_DAYS,
        }
        return [
            self._record_incident(
                incident_type="signal_evaluation_stale",
                severity=severity,
                target="signals",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    def _detect_alpha_report_stale(self, ctx: RunContext) -> list[dict[str, Any]]:
        """pipeline_events 'alpha_report_run' 의 **마지막 성공 stage** 공백 검사 (#894).

        heartbeat 공백이 아니라 *성공* 공백을 재는 게 핵심이다. cron 이 매일
        ('0 9 * * *') 이라 `NURI_ROLE` 이 비어 있어도 heartbeat 는 매일 찍힌다 —
        공백만 보면 설정 오류를 영영 못 잡는데, 그게 #894 가 잡으라는 바로 그
        케이스다 (리포트가 판정일까지 한 번도 안 나가는 상태).

        한 번도 stage 된 적 없으면 최초 heartbeat 를 기준으로 잰다 — 신규 배포에서
        role 이 처음부터 누락된 경우가 정확히 여기 걸린다. heartbeat 가 전무하면
        skip (미배포 / 신규 DB — scheduler_heartbeat 와 동일한 취급).
        """
        rows = query(
            """SELECT MIN(timestamp) AS first_run,
                      MAX(timestamp) AS last_run,
                      MAX(CASE WHEN json_valid(payload)
                                AND json_extract(payload, '$.staged') = 1
                               THEN timestamp END) AS last_staged
               FROM pipeline_events
               WHERE event_type = 'alpha_report_run'"""
        )
        if not rows or not rows[0]["first_run"]:
            return []
        row = rows[0]
        last_staged = row["last_staged"]
        # 성공분이 없으면 '언제부터 성공 없이 돌고 있나' = 최초 heartbeat 이후 경과.
        anchor = last_staged or row["first_run"]
        anchor_dt = datetime.strptime(str(anchor)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        days = (kst_now().date() - to_kst(anchor_dt).date()).days
        if days < ALPHA_REPORT_STALE_DAYS:
            return []

        # 마지막 실행의 skip 사유를 붙여 조치가 바로 나오게 한다 (역할 누락인지 예외인지).
        last_rows = query(
            """SELECT payload FROM pipeline_events
               WHERE event_type = 'alpha_report_run'
               ORDER BY timestamp DESC LIMIT 1"""
        )
        # payload 는 인시던트에 *사유* 를 붙이려고 읽는다. 인시던트를 낼지 말지는 이미
        # 위에서 정해졌으므로, 여기서 무슨 일이 나든 발화를 막아선 안 된다 (#927).
        # 깨진 payload 로 detector 가 죽으면 "리포트가 안 나간다" 는 사실까지 같이 사라진다.
        # `except Exception` 이 넓은 건 의도다 — 비-dict JSON('null'/'[]'/'"x"'/'5')이
        # `.get` 에서 내는 AttributeError 가 좁은 튜플에 안 걸려서 실제로 전파됐다.
        reason = "unknown"
        payload: dict[str, Any] = {}
        try:
            raw = json.loads(last_rows[0]["payload"]) if last_rows and last_rows[0]["payload"] else {}
            payload = raw if isinstance(raw, dict) else {}
            if not isinstance(raw, dict):
                reason = "unparseable"
            elif payload.get("error"):
                reason = "error"
            elif not payload.get("role_ok"):
                reason = "role_missing"
            elif payload.get("already_emitted"):
                reason = "already_emitted"
            else:
                reason = "staged"
        except Exception:  # noqa: BLE001 — 사유 추출 실패가 인시던트 발화를 막으면 안 된다
            reason = "unparseable"
            payload = {}

        evidence = {
            "last_staged_at_utc": str(last_staged) if last_staged else None,
            "never_staged": last_staged is None,
            "days_since_staged": days,
            "threshold_days": ALPHA_REPORT_STALE_DAYS,
            "last_run_at_utc": str(row["last_run"]),
            "last_skip_reason": reason,
            "last_error": payload.get("error"),
        }
        return [
            self._record_incident(
                incident_type="alpha_report_stale",
                severity="warning",
                target="alpha_report",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    def _detect_local_backup_stale(self, ctx: RunContext) -> list[dict[str, Any]]:
        if _machine_role() != "primary":
            return []

        now = kst_now().timestamp()
        latest = None
        invalid: dict[str, int] = {}
        try:
            files = list((REPO_ROOT / "data/backups").iterdir())
        except FileNotFoundError:
            reason = "missing_directory"
        else:
            for path in files:
                if not path.match("snapshot_*.db"):
                    continue
                try:
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    if info.st_mtime > now:
                        problem = "future"
                    elif not info.st_size:
                        problem = "empty"
                    elif not _snapshot_size_matches(path, info.st_size):
                        problem = "incomplete"
                    else:
                        latest = max(latest, info.st_mtime) if latest is not None else info.st_mtime
                        continue
                except FileNotFoundError:
                    continue
                invalid[problem] = invalid.get(problem, 0) + 1
            reason = "invalid" if invalid else "missing_snapshot"

        age = (now - latest) / 3600 if latest is not None else None
        if age is not None:
            if age <= LOCAL_BACKUP_STALE_HOURS:
                return []
            reason = "stale"
        return [
            self._record_incident(
                incident_type="local_backup_stale",
                severity="warning",
                target="local_backup",
                evidence={
                    "reason": reason,
                    "invalid": invalid,
                    "age_hours": round(age, 2) if age is not None else None,
                    "threshold_hours": LOCAL_BACKUP_STALE_HOURS,
                    "last_backup_utc": _utc_str(latest) if latest is not None else None,
                },
                ctx=ctx,
            )
        ]

    def _detect_replica_stale(self, ctx: RunContext) -> list[dict[str, Any]]:
        """DR 복제가 멎었다 (#1531).

        2026-09-12 14:46 부터 `state_replicator.sh primary` 가 **534 회 연속** 실패했는데
        9 일간 아무 신호가 없었다. launchd 잡의 exit 2 를 보는 게 아무것도 없고,
        `make state-verify` 는 사람이 쳐야 하는 데다 **복제본의 나이를 안 본다** — replica
        모드는 가장 최근 `.db` 를 찾아 digest 만 찍고 "✅ replica verify OK" 로 끝나서 9 일
        된 파일도 통과했다. 그래서 신선도 축을 스크립트가 아니라 **시간당 도는 이 스캔**에
        붙인다. 그쪽만 고치면 침묵은 그대로다.

        판정은 성공 마커 mtime 하나다. 로그 최신 줄을 보면 안 된다 — 이 잡은 실패해도
        로그에 계속 쓰므로 "최근 줄이 있다" 가 성공을 뜻하지 않는다. 실제로 9 일간 매시간
        실패 줄이 쌓였고, 로그 기반 술어였다면 내내 초록이었다.

        primary 에서만 본다. 마커는 push 를 **보내는** 쪽이 남기므로 replica 머신에는
        존재할 이유가 없고, 거기서 켜면 영구 발화한다.
        """
        if _machine_role() != "primary":
            return []

        import time as _time

        marker = REPO_ROOT / "data" / "replicas" / ".last_push_ok"
        now = _time.time()

        try:
            marker_mtime: float | None = marker.stat().st_mtime
        except OSError:
            marker_mtime = None

        if marker_mtime is not None:
            age_h = (now - marker_mtime) / 3600.0
            if age_h <= REPLICA_STALE_HOURS:
                return []
            reason = "stale"
        else:
            # 마커 부재는 "한 번도 성공 안 함" 과 "이 커밋 이전부터 돌고 있었음" 이 겹친다.
            # 후자는 배포 직후 한 주기 동안만이고, 그 뒤 첫 성공이 마커를 만든다. 임계를
            # 넘긴 부재만 사고로 치면 그 창을 오보 없이 넘긴다 — 판단 근거가 없으므로
            # 복제본 자체의 나이로 대신 잰다.
            replica_mod_times: list[float] = []
            for f in (REPO_ROOT / "data" / "replicas").glob("*.db"):
                try:
                    replica_mod_times.append(f.stat().st_mtime)
                except OSError:
                    continue
            if not replica_mod_times:
                return []
            age_h = (now - max(replica_mod_times)) / 3600.0
            if age_h <= REPLICA_STALE_HOURS:
                return []
            reason = "marker_missing"

        return [
            self._record_incident(
                incident_type="replica_stale",
                severity="warning",
                target="dr_replica",
                evidence={
                    "reason": reason,
                    "age_hours": round(age_h, 1),
                    "threshold_hours": REPLICA_STALE_HOURS,
                    "marker_mtime_utc": _utc_str(marker_mtime) if marker_mtime is not None else None,
                    "hint": (
                        "state_replicator.sh primary 의 push 실패 — 수신측 SSH(원격 로그인) 와 "
                        "DEV2_PATH 를 볼 것. 복구 지점이 age_hours 만큼 밀려 있다"
                    ),
                },
                ctx=ctx,
            )
        ]

    def _detect_frontend_build_stale(self, ctx: RunContext) -> list[dict[str, Any]]:
        """프로덕션 프론트 빌드가 코드보다 낡았거나 빌드/재기동이 실패한 채 남아 있다 (#1463).

        primary(Mac mini) 에서만 본다 — dev 머신의 `.next` 는 의미가 없다. 술어는 배포
        스크립트(`build_frontend.sh`)와 **같은 것**을 쓴다: `git log -1 --format=%ct -- frontend/`
        대 `.next/BUILD_ID` mtime. 거기에 그 스크립트가 남기는 마커 둘을 더한다 — 마커 없이
        mtime 비교만 하면 "같은 커밋은 재시도하지 않는다" 는 스크립트 계약 때문에 **계속
        실패하는 빌드**가 영영 안 보인다. 그게 이 이슈가 잡으라는 바로 그 경우다.

        발화 우선순위: 빌드 실패 > 재기동 실패 > 단순 드리프트. 셋 다 target 이 같아
        UNIQUE 로 한 row 에 묶이고, 조건이 풀리면 `_auto_resolve` 가 닫는다.
        """
        if _machine_role() != "primary":
            return []
        if not FRONTEND_DIR.is_dir():
            return []

        import subprocess
        import time as _time

        failed_mark = FRONTEND_DIR / ".next.failed"
        pending_mark = FRONTEND_DIR / ".next.restart_pending"
        build_id = FRONTEND_DIR / ".next" / "BUILD_ID"
        try:
            built_epoch = build_id.stat().st_mtime
        except OSError:
            built_epoch = 0.0

        # 빌드 진행 중(락 보유 pid 생존)이면 판정하지 않는다 — 빌드 중에는 .next 가 .next.bak 으로
        # 비켜나 BUILD_ID 가 1~3분 부재하고, 시간당 스캔이 그 창에 겹치면 build_missing 오보가 난다.
        lock_pid = FRONTEND_DIR / ".next.lock" / "pid"
        try:
            lock_pid_text = lock_pid.read_text().strip()
        except OSError:
            lock_pid_text = ""
        if lock_pid_text and _pid_alive(lock_pid_text):
            return []

        # git 실패는 예외로 올린다 — _scan 이 detector 이름을 target 으로 한 db_lock 항목을 output 에
        # 남긴다(DB 미기록, sre_scan 로그로만). 조용한 [] 보다는 낫지만 알림은 아니다.
        proc = subprocess.run(
            ["git", "log", "-1", "--format=%ct %H", "--", "frontend/"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=FRONTEND_GIT_TIMEOUT_SEC,
            check=True,
        )
        parts = proc.stdout.split()
        code_epoch = float(parts[0]) if parts else 0.0
        code_sha = parts[1] if len(parts) > 1 else None

        now = _time.time()
        # "낡음" 은 버전 간격이 아니라 **미빌드 지속 시간**이다. 커밋−빌드 간격은 마커 없이 실패하는
        # 경로(npm 부재 · 락 경합)에서 영원히 같은 값이라 임계를 못 넘긴다 — 코드가 빌드보다 새로운
        # 채로 지금까지 얼마나 지났는지를 잰다 (Codex 리뷰 P1).
        unbuilt_min = (now - code_epoch) / 60.0 if code_epoch > built_epoch else 0.0
        # 실패 마커는 지금 코드의 sha 일 때만 "실패" 다 — 새 커밋이 오면 다음 주기가 마커를 지우고
        # 재시도하므로, 그 5분 창의 옛 sha 는 실패가 아니라 아직 안 돈 빌드다.
        try:
            failed_sha: str | None = failed_mark.read_text().strip()[:40] or None
        except OSError:
            failed_sha = None
        try:
            pending_mtime: float | None = pending_mark.stat().st_mtime
        except OSError:
            pending_mtime = None
        reason: str | None = None
        if failed_sha and (code_sha is None or failed_sha == code_sha):
            reason = "build_failed"
        elif pending_mtime is not None and (now - pending_mtime) / 60.0 > FRONTEND_BUILD_STALE_MIN:
            reason = "restart_failed"
        elif unbuilt_min > FRONTEND_BUILD_STALE_MIN:
            reason = "stale"
        if reason is None:
            return []

        evidence = {
            "reason": reason,
            "failed_commit": failed_sha if reason == "build_failed" else None,
            "code_commit": code_sha,
            "code_committed_at_utc": _utc_str(code_epoch) if code_epoch else None,
            "build_id_mtime_utc": _utc_str(built_epoch) if built_epoch else None,
            "build_missing": built_epoch == 0.0,
            "unbuilt_minutes": round(unbuilt_min, 1),
            "threshold_min": FRONTEND_BUILD_STALE_MIN,
        }
        return [
            self._record_incident(
                incident_type="frontend_build_stale",
                severity="warning",
                target="frontend_build",
                evidence=evidence,
                ctx=ctx,
            )
        ]

    # ─── helpers ─────────────────────────────────────────────

    def _record_incident(
        self,
        incident_type: str,
        severity: str,
        target: str,
        evidence: dict[str, Any],
        ctx: RunContext,
    ) -> dict[str, Any]:
        """log_incident 호출 + 신규/에스컬레이션 여부 판정 + Discord publish 라우팅.

        is_new 판정: log_incident 호출 직전 open/acknowledged row 존재 여부.
        신규 INSERT 이거나 기존 warning/info 가 critical 로 승격된 경우만 Discord publish.
        """
        # 신규/승격 여부 판정 (log_incident 호출 전 미리 검사 — race condition tolerable for SRE).
        existing_rows = query(
            """SELECT incident_id, severity FROM incidents
               WHERE incident_type = ? AND target = ? AND status IN ('open', 'acknowledged')
               ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END, incident_id DESC
               LIMIT 1""",
            (incident_type, target),
        )
        is_new = len(existing_rows) == 0
        prev_severity = str(existing_rows[0]["severity"]) if existing_rows else None
        escalated_to_critical = not is_new and severity == "critical" and prev_severity != "critical"

        incident_id = log_incident(
            incident_type=incident_type,
            severity=severity,
            target=target,
            evidence=evidence,
            run_id=ctx.run_id,
        )

        if (is_new and severity in ("critical", "warning")) or escalated_to_critical:
            self._publish_alert(incident_id, incident_type, severity, target, evidence, ctx.run_id)

        return {
            "incident_id": incident_id,
            "incident_type": incident_type,
            "severity": severity,
            "target": target,
            "evidence": evidence,
            "is_new": is_new,
        }

    # ─── action: acknowledge ─────────────────────────────────

    @staticmethod
    def _acknowledge(input_data: dict[str, Any]) -> ActorResult:
        incident_id = input_data.get("incident_id")
        if not isinstance(incident_id, int):
            return ActorResult(
                output={"error": "incident_id (int) required"},
                outcome=Outcome.BLOCK,
                input_summary="acknowledge",
            )
        ok = db_acknowledge_incident(incident_id=incident_id)
        if not ok:
            return ActorResult(
                output={"error": f"incident {incident_id} not found or not open"},
                outcome=Outcome.BLOCK,
                input_summary=f"acknowledge {incident_id}",
            )
        return ActorResult(
            output={"incident_id": incident_id, "status": "acknowledged"},
            outcome=Outcome.PASS,
            input_summary=f"acknowledge {incident_id}",
        )

    # ─── action: resolve ─────────────────────────────────────

    @staticmethod
    def _resolve(input_data: dict[str, Any]) -> ActorResult:
        incident_id = input_data.get("incident_id")
        if not isinstance(incident_id, int):
            return ActorResult(
                output={"error": "incident_id (int) required"},
                outcome=Outcome.BLOCK,
                input_summary="resolve",
            )
        ok = db_resolve_incident(incident_id=incident_id)
        if not ok:
            return ActorResult(
                output={"error": f"incident {incident_id} not in open/acknowledged state"},
                outcome=Outcome.BLOCK,
                input_summary=f"resolve {incident_id}",
            )
        return ActorResult(
            output={"incident_id": incident_id, "status": "resolved"},
            outcome=Outcome.PASS,
            input_summary=f"resolve {incident_id}",
        )

    # ─── action: list_open ───────────────────────────────────

    @staticmethod
    def _list_open(input_data: dict[str, Any]) -> ActorResult:
        severity = input_data.get("severity")  # optional filter
        limit = int(input_data.get("limit", 100))
        sql = "SELECT * FROM incidents WHERE status = 'open'"
        params: list[Any] = []
        if severity:
            if severity not in ("critical", "warning", "info"):
                return ActorResult(
                    output={"error": f"severity must be critical/warning/info, got {severity!r}"},
                    outcome=Outcome.BLOCK,
                    input_summary="list_open",
                )
            sql += " AND severity = ?"
            params.append(severity)
        sql += " ORDER BY last_detected_at DESC, incident_id DESC LIMIT ?"
        params.append(limit)
        rows = query(sql, tuple(params))
        items = [dict(r) for r in rows]
        return ActorResult(
            output={"count": len(items), "incidents": items},
            outcome=Outcome.PASS,
            sample_n=len(items),
            input_summary=f"list_open (n={len(items)})",
        )

    # ─── Discord publish (best-effort) ───────────────────────

    @staticmethod
    def _publish_alert(
        incident_id: int,
        incident_type: str,
        severity: str,
        target: str,
        evidence: dict[str, Any],
        run_id: str,
    ) -> None:
        """critical → #incidents, warning → #ops outbox (PR3 Codex Round 6). info X."""
        try:
            from nuri.agents.discord.outbox import stage_incident, stage_ops

            if severity == "critical":
                stage_fn = stage_incident
                priority = "high"
            elif severity == "warning":
                stage_fn = stage_ops
                priority = "normal"
            else:
                return

            stage_fn(
                payload={
                    "kind": f"sre_{incident_type}",
                    # cryptic "type severity on target (incident_id=...)" 대신 영향 수치 한 줄.
                    "summary": _human_incident_summary(incident_type, target, evidence),
                    "incident_id": incident_id,
                    "incident_type": incident_type,
                    "severity": severity,
                    "target": target,
                    "evidence": evidence,
                },
                priority=priority,
                dedupe_key=f"sre_incident:{incident_id}",
                actor_name="sre-incident-agent",
                run_id=run_id,
            )
        except Exception:  # noqa: BLE001
            # 발행 실패로 액터를 죽이지 않는다(#894) — 다만 **조용히** 넘기지도 않는다.
            logger.exception("outbox staging 실패: stage_fn")


def _missed_eval_days(last_run_utc: str, now: datetime) -> int:
    """마지막 heartbeat 이후 놓친 평가 예정일(KST 화~토) 수 (#825).

    pipeline_events.timestamp 는 sqlite DEFAULT datetime('now') = **UTC** —
    KST 변환 없이 날짜를 자르면 07:00 KST 실행분이 전날로 밀려 1일 과대 계상
    (07:00 KST = 전날 22:00 UTC).
    **Test:** tests/agents/test_sre_incident_agent.py::TestMissedEvalDays
    ::test_utc_timestamp_converted_to_kst — to_kst 변환을 제거하면 FAIL.

    당일은 SIGNAL_EVAL_GRACE_HOUR(KST) 이후에만 미실행으로 계상 —
    07:00 cron 이 아직 안 돈 새벽 scan 의 false positive 방지.
    """
    last_utc = datetime.strptime(last_run_utc[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    last_date = to_kst(last_utc).date()  # to_kst 는 naive 를 UTC 로 간주
    today = now.date()
    missed = 0
    day = last_date + timedelta(days=1)
    while day <= today:
        if day == today and now.hour < SIGNAL_EVAL_GRACE_HOUR:
            break
        if day.weekday() in SIGNAL_EVAL_WEEKDAYS:
            missed += 1
        day += timedelta(days=1)
    return missed


def _snapshot_size_matches(path: Path, size: int) -> bool:
    """기존 스냅샷도 잘린 파일이면 제외한다. 전체 무결성 검사 대신 SQLite 헤더만 읽는다."""
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\0") or header[24:28] != header[92:96]:
        return False
    page_size = int.from_bytes(header[16:18], "big")
    if page_size == 1:
        page_size = 65536
    pages = int.from_bytes(header[28:32], "big")
    return page_size >= 512 and page_size.bit_count() == 1 and pages * page_size == size


def _human_incident_summary(incident_type: str, target: str, evidence: dict[str, Any]) -> str:
    """인시던트 영향을 담은 사람이 읽는 한 줄 (evidence 수치 활용).

    #incidents 디지스트가 cryptic "type severity on target" 대신 "무엇이/얼마나"
    를 보이게 한다 ([[feedback_alert_readability]] 의미+영향). 의미/조치는 outbox
    _SRE_KIND_META 가 그룹 단위로 붙인다.
    """
    e = evidence
    if incident_type == "local_backup_stale":
        if e.get("age_hours") is not None:
            return f"마지막 정상 백업 이후 {e['age_hours']:.1f}시간 경과 (기준 {e['threshold_hours']}시간)"
        if e.get("reason") == "missing_directory":
            return "로컬 백업 폴더 없음"
        if invalid := e.get("invalid"):
            return (
                f"정상 백업 없음 — 빈 파일 {invalid.get('empty', 0)}개, "
                f"불완전 {invalid.get('incomplete', 0)}개, 미래 시각 {invalid.get('future', 0)}개"
            )
        return "로컬 백업 파일 없음"
    if incident_type == "scheduler_heartbeat":
        return f"{target} — {e.get('age_minutes', 0):.0f}분째 갱신 없음 (임계 {e.get('warn_threshold_min', 30):.0f}분)"
    if incident_type == "disk_full":
        return f"{target} — 사용률 {e.get('percent_used', 0):.0f}% (여유 {e.get('free_gb', 0):.0f}GB)"
    if incident_type == "db_lock":
        return f"{target} — DB 접근 실패: {e.get('error', '?')}"
    if incident_type == "scan_failure":
        return f"감시 {target} 자체가 죽음 — {e.get('error', '?')}"
    if incident_type == "orphan_run":
        return f"{target} 작업 — {e.get('age_hours', 0):.1f}h 미완료(orphan)"
    if incident_type == "actor_failure_streak":
        return f"{target} — {e.get('consecutive_failures', 0)}회 연속 실패"
    if incident_type == "data_freshness_critical":
        keys = ", ".join((e.get("fail_keys") or [])[:3])
        return f"데이터 소스 {e.get('fail_count', 0)}개 stale: {keys}"
    if incident_type == "signal_evaluation_stale":
        return (
            f"{target} — {e.get('missed_eval_days', 0)}영업일째 시그널 평가 미실행 "
            f"(마지막 {e.get('last_evaluated_at_utc', '?')} UTC)"
        )
    if incident_type == "alpha_report_stale":
        cause = {
            "role_missing": "NURI_ROLE 미설정 — scheduler plist EnvironmentVariables 확인",
            "error": f"실행 예외: {e.get('last_error') or '?'}",
            "already_emitted": "중복 판정이 계속 True — dedupe 로직 점검",
        }.get(str(e.get("last_skip_reason")), "원인 미상")
        when = "한 번도 발화 없음" if e.get("never_staged") else f"마지막 {e.get('last_staged_at_utc', '?')} UTC"
        return f"§3.11 월간 alpha 리포트 — {e.get('days_since_staged', 0)}일째 미발화 ({when}). {cause}"
    if incident_type == "frontend_build_stale":
        reason = str(e.get("reason"))
        if reason == "build_failed":
            return (
                f"프로덕션 대시보드 빌드 실패 — 커밋 {str(e.get('failed_commit') or '?')[:8]} 에서 실패한 채 "
                f"이전 빌드 서빙 중 (같은 커밋은 자동 재시도 없음)"
            )
        if reason == "restart_failed":
            return "프로덕션 대시보드 — 새 빌드는 있으나 재기동/응답 확인 실패가 1h 넘게 지속"
        if e.get("build_missing"):
            return "프로덕션 대시보드 — 빌드 산출물(.next/BUILD_ID) 자체가 없음"
        return (
            f"프로덕션 대시보드 — 새 코드가 {e.get('unbuilt_minutes', 0):.0f}분째 미빌드 "
            f"(코드 {e.get('code_committed_at_utc', '?')} UTC > 빌드 {e.get('build_id_mtime_utc', '?')} UTC)"
        )
    return f"{incident_type} on {target}"


def _pid_alive(pid_text: str) -> bool:
    """락 파일의 pid 가 살아 있나 — build_frontend.sh 의 take_lock 과 같은 `kill -0` 판정."""
    import os

    try:
        os.kill(int(pid_text), 0)
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def _utc_str(epoch: float) -> str:
    """epoch → 'YYYY-MM-DD HH:MM:SS' (UTC) — 다른 detector 의 *_utc 필드와 같은 표기."""
    from datetime import UTC

    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def _short_json(payload: dict[str, Any], max_len: int = 800) -> str:
    """Discord embed 용 짧은 JSON 직렬화 — long evidence 잘라서 truncate."""
    import json as _json

    s = _json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    if len(s) > max_len:
        s = s[:max_len] + "\n... (truncated)"
    return s


def main(argv: list[str] | None = None) -> int:
    """CLI: python -m nuri.agents.actors.sre_incident_agent <action> [...]

    Examples:
        python -m nuri.agents.actors.sre_incident_agent scan
        python -m nuri.agents.actors.sre_incident_agent list_open --severity critical
        python -m nuri.agents.actors.sre_incident_agent acknowledge --incident-id 42
        python -m nuri.agents.actors.sre_incident_agent resolve --incident-id 42
    """
    import argparse
    import json as _json
    import sys

    parser = argparse.ArgumentParser(prog="sre-incident-agent")
    parser.add_argument("action", choices=SREIncidentAgent.VALID_ACTIONS)
    parser.add_argument("--incident-id", type=int, default=None)
    parser.add_argument("--severity", default=None, choices=[None, "critical", "warning", "info"])
    parser.add_argument("--limit", type=int, default=100)

    args = parser.parse_args(argv)
    payload: dict[str, Any] = {"action": args.action, "limit": args.limit}
    if args.incident_id is not None:
        payload["incident_id"] = args.incident_id
    if args.severity:
        payload["severity"] = args.severity

    actor = SREIncidentAgent()
    try:
        result = actor.run(payload)
    except Exception as exc:
        print(_json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(_json.dumps(result.output, indent=2, ensure_ascii=False, default=str))
    if result.outcome == Outcome.PASS:
        return 0
    if result.outcome == Outcome.WARN:
        return 1
    return 2  # BLOCK or ERROR


if __name__ == "__main__":
    import sys

    sys.exit(main())
