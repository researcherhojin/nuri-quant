"""Tests for pipeline API routes.

Merged from two sources:
- Original `tests/api/test_pipeline.py` (split from test_api_all.py) — `TestPipelineAPI`.
- `tests/test_pipeline_api.py` (Pipeline API + Dashboard v2 통합 테스트) —
  `TestDashboardV2`, `TestPipelineStatus`, `TestPipelineTimeline`, `TestPipelineRun`,
  `TestFreshness`, `TestCoreEvents`, `TestCoreFreshness`, `TestSchedulerHealth`,
  `TestWriteHeartbeat`.

Both target `nuri/api/routes/pipeline.py` + related pipeline observability modules.
"""

import asyncio
import json
import time as _time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from nuri.core.db import get_db, init_db, upsert_macro, upsert_portfolio, upsert_prices
from nuri.core.timezone import kst_now, today_kst
from tests.api._helpers import _csv_file  # noqa: F401

# ═══════════════════════════════════════════════════════════════════════════
# Module-level fixtures (override conftest.py for this file — rate limiter
# must be disabled for parallel xdist runs on pipeline endpoints)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def db_path(tmp_path):
    """테스트용 DB 생성."""
    from nuri.core.db import init_db as _init_db

    path = tmp_path / "test.db"
    _init_db(path)
    return path


@pytest.fixture()
def client(db_path, monkeypatch):
    """테스트용 DB로 격리된 FastAPI TestClient."""
    import nuri.core.db as db_mod

    monkeypatch.setattr(db_mod, "DB_PATH", db_path)

    from nuri.api.main import app

    return TestClient(app)


@pytest.fixture()
def dashboard_fast_client(client, monkeypatch):
    """Dashboard-focused fast client for payload-shape tests."""
    import nuri.api.routes.dashboard as dashboard_mod

    monkeypatch.setattr(
        dashboard_mod,
        "_get_cached_regime",
        lambda: {
            "regime": "bull_low_vol",
            "trend": "bull",
            "volatility": "low",
            "confidence": 85,
            "vix": None,
            "fear_greed": None,
        },
    )
    monkeypatch.setattr(
        dashboard_mod,
        "_get_macro",
        lambda: {"score": 65, "interpretation": "Positive"},
    )
    monkeypatch.setattr(dashboard_mod, "_get_gate_score", lambda: 80)
    monkeypatch.setattr(dashboard_mod, "_get_active_alerts", lambda: [])
    monkeypatch.setattr(dashboard_mod, "_get_freshness", lambda: {})
    monkeypatch.setattr(dashboard_mod, "_get_pipeline_status", lambda: {})
    monkeypatch.setattr(dashboard_mod, "_get_upcoming_events", lambda: [])
    return client


# ═══════════════════════════════════════════════════════════════════════════
# Module-level seed helpers (used by TestDashboardV2, TestPipelineStatus, etc.)
# Named `_seed_*_for_pipeline` to avoid shadowing conftest fixtures.
# ═══════════════════════════════════════════════════════════════════════════


def _seed_recommendations_for_pipeline(db_path, date=None):
    """테스트용 recommendations 데이터 삽입."""
    from nuri.core.db import get_db as _get_db

    if date is None:
        date = today_kst()

    recs = [
        (date, "AAPL", "BUY", 0.85, "bull_low_vol", "RSI oversold + MACD cross", 180.0),
        (date, "NVDA", "BUY", 0.72, "bull_low_vol", "SMA golden cross", 168.0),
        (date, "TSLA", "SELL", 0.90, "sideways_high_vol", "RSI overbought", 250.0),
        (date, "META", "HOLD", 0.45, "bull_low_vol", "Mixed signals", 500.0),
    ]
    with _get_db(db_path) as conn:
        conn.executemany(
            """INSERT INTO recommendations (date, ticker, action, confidence, regime, signals, entry_price)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            recs,
        )


def _seed_pipeline_events_for_pipeline(db_path):
    """테스트용 pipeline_events 데이터 삽입."""
    from nuri.core.db import get_db as _get_db

    events = [
        ("step_success", "collect", json.dumps({"detail": "11 collectors"}), 5000, 1500, None),
        ("step_success", "consensus", json.dumps({"detail": "regime=bull_low_vol"}), 3200, 1, None),
        ("step_failed", "decide", json.dumps({"error": "timeout"}), 60000, 0, None),
    ]
    with _get_db(db_path) as conn:
        conn.executemany(
            """INSERT INTO pipeline_events (event_type, step, payload, duration_ms, record_count, causation_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            events,
        )


def _seed_prices_for_pipeline(db_path):
    """테스트용 prices 데이터 삽입 (신선도 테스트용)."""
    from nuri.core.db import get_db as _get_db

    today = today_kst()
    with _get_db(db_path) as conn:
        conn.execute(
            "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("AAPL", today, 180, 185, 179, 183, 50000000),
        )
        # freshness 정책이 SPY 기준으로 조회하므로 SPY도 추가
        conn.execute(
            "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("SPY", today, 580, 585, 578, 583, 80000000),
        )


class TestPipelineAPI:
    """Cover lines 21-22, 90-93, 108-110, 115, 117-129."""

    @pytest.fixture()
    def _client(self, db_path, monkeypatch):
        import nuri.core.db as db_mod

        monkeypatch.setattr(db_mod, "DB_PATH", db_path)
        from nuri.api.main import app

        return TestClient(app)

    def test_scheduler_health_no_file(self, _client, monkeypatch, tmp_path):
        """Scheduler health when no heartbeat file (lines 21-22)."""
        import nuri.api.routes.pipeline as pipeline_mod

        monkeypatch.setattr(pipeline_mod, "_HEARTBEAT_PATH", tmp_path / "nonexistent")
        resp = _client.get("/api/scheduler/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "unknown"

    def test_scheduler_health_valid(self, _client, monkeypatch, tmp_path):
        """Scheduler health with valid heartbeat."""
        import nuri.api.routes.pipeline as pipeline_mod

        hb_path = tmp_path / ".scheduler_heartbeat"
        from nuri.core.timezone import kst_now

        hb_path.write_text(kst_now().replace(tzinfo=None).isoformat())
        monkeypatch.setattr(pipeline_mod, "_HEARTBEAT_PATH", hb_path)
        resp = _client.get("/api/scheduler/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"

    def test_pipeline_status(self, _client):
        """Pipeline status endpoint."""
        resp = _client.get("/api/pipeline/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "steps" in data

    def test_pipeline_timeline(self, _client):
        """Pipeline timeline endpoint."""
        resp = _client.get("/api/pipeline/timeline?limit=10")
        assert resp.status_code == 200

    def test_pipeline_timeline_unknown_step_is_empty(self, _client):
        """모르는 스텝은 400 이 아니라 빈 목록 (#1785)."""
        resp = _client.get("/api/pipeline/timeline?step=invalid")
        assert resp.status_code == 200
        assert resp.json()["events"] == []

    def test_freshness_endpoint(self, _client):
        """Freshness endpoint."""
        resp = _client.get("/api/freshness")
        assert resp.status_code == 200


# ═══════════════════════════════════════════════════════════════════════════
# Merged from tests/test_pipeline_api.py — Dashboard v2 + pipeline endpoints
# + core events/freshness + scheduler health + heartbeat writer.
# ═══════════════════════════════════════════════════════════════════════════


class TestDashboardV2:
    def test_dashboard_returns_fast(self, dashboard_fast_client, db_path):
        """추천 데이터가 있을 때 대시보드 응답 검증."""
        _seed_recommendations_for_pipeline(db_path)
        _seed_pipeline_events_for_pipeline(db_path)
        _seed_prices_for_pipeline(db_path)

        r = dashboard_fast_client.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()

        # 필수 필드 확인
        assert "verdict" in data
        assert "verdict_level" in data
        assert "regime" in data
        assert "actions" in data
        assert "alerts" in data
        assert "gate_score" in data
        assert "freshness" in data
        assert "pipeline_status" in data

    def test_dashboard_without_recommendations(self, dashboard_fast_client, db_path):
        """빈 DB에서도 에러 없이 정상 응답."""
        # 캐시 무효화 (이전 테스트 결과가 남아있을 수 있음)
        from nuri.api.routes.dashboard import _cache

        _cache["data"] = None
        _cache["timestamp"] = 0
        r = dashboard_fast_client.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()

        assert "verdict" in data
        assert "actions" in data
        assert data["actions"] == []
        assert "freshness" in data
        assert "pipeline_status" in data

    def test_dashboard_actions_from_db(self, dashboard_fast_client, db_path):
        """recommendations 테이블에서 액션을 올바르게 읽는지 확인."""
        _seed_recommendations_for_pipeline(db_path)

        # 캐시 무효화
        from nuri.api.routes.dashboard import _cache

        _cache["data"] = None
        _cache["timestamp"] = 0

        r = dashboard_fast_client.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()

        actions = data["actions"]
        tickers = [a["ticker"] for a in actions]
        # BUY: AAPL(85%), NVDA(72%) 둘 다 >= 50%
        assert "AAPL" in tickers
        assert "NVDA" in tickers
        # SELL: TSLA(90%) >= 70%
        assert "TSLA" in tickers
        # HOLD: META(45%) < 50% → 포함 안 됨
        assert "META" not in tickers

    def test_dashboard_cached(self, dashboard_fast_client, db_path):
        """두 번 호출 — 캐시 사용."""
        r1 = dashboard_fast_client.get("/api/dashboard")
        r2 = dashboard_fast_client.get("/api/dashboard")
        assert r1.status_code == 200
        assert r2.status_code == 200

    def test_dashboard_freshness_fields(self, dashboard_fast_client, db_path):
        """신선도 정보 존재 확인."""
        _seed_prices_for_pipeline(db_path)

        from nuri.api.routes.dashboard import _cache

        _cache["data"] = None
        _cache["timestamp"] = 0

        r = dashboard_fast_client.get("/api/dashboard")
        assert r.status_code == 200
        data = r.json()

        freshness = data["freshness"]
        # prices 데이터를 넣었으므로 prices 키가 있어야 함
        if "prices" in freshness:
            assert "status" in freshness["prices"]
            assert "age_hours" in freshness["prices"]


class TestPipelineStatus:
    def test_pipeline_status_endpoint(self, client, db_path):
        """파이프라인 상태 엔드포인트 기본 동작."""
        r = client.get("/api/pipeline/status")
        assert r.status_code == 200
        data = r.json()

        assert "steps" in data
        assert "freshness" in data
        # steps 는 프론트 PipelineStep[] 계약: 배열, 각 원소에 step/label/status 등.
        # (과거 dict 반환 → 프론트가 array 로 소비 못해 DAG 가 하드코딩 fallback 했던 버그의 회귀 가드.)
        steps = data["steps"]
        assert isinstance(steps, list)
        by_step = {s["step"]: s for s in steps}
        for step in ("collect", "analyze", "consensus", "decide", "track"):
            assert step in by_step
            s = by_step[step]
            assert s["status"] in ("idle", "running", "done", "error")  # 프론트 enum
            assert "label" in s and "description" in s and "record_count" in s

    def test_pipeline_status_with_events(self, client, db_path):
        """이벤트 데이터 있을 때 상태가 프론트 enum 으로 매핑되어 반영되는지 확인."""
        _seed_pipeline_events_for_pipeline(db_path)

        r = client.get("/api/pipeline/status")
        assert r.status_code == 200
        data = r.json()

        by_step = {s["step"]: s for s in data["steps"]}
        # step_success(collect) -> done, step_failed(decide) -> error
        assert by_step["collect"]["status"] == "done"
        assert by_step["collect"]["record_count"] == 1500  # seed record_count 컬럼 반영
        assert by_step["decide"]["status"] == "error"

    def test_pipeline_times_leave_the_api_as_kst_with_offset(self, client, db_path):
        """#1675: pipeline_events·decisions 의 UTC 텍스트가 오프셋 없이 나가면 화면이 9시간 어긋난다."""
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO pipeline_events (event_type, step, timestamp) VALUES ('step_completed', 'collect', ?)",
                ("2026-10-06 20:45:00",),
            )
            conn.execute(
                "INSERT INTO decisions (date, ticker, action, created_at) VALUES ('2026-10-06', 'AAA', 'HOLD', ?)",
                ("2026-10-05 22:05:04",),
            )

        by_step = {s["step"]: s for s in client.get("/api/pipeline/status").json()["steps"]}
        assert by_step["collect"]["last_updated"] == "2026-10-07T05:45:00+09:00"
        assert by_step["decide"]["artifact"]["recorded_at"] == "2026-10-06T07:05:04+09:00"
        assert by_step["decide"]["artifact"]["date"] == "2026-10-06"  # 판정일은 그대로

        events = client.get("/api/pipeline/timeline?step=collect").json()["events"]
        assert events[0]["timestamp"] == "2026-10-07T05:45:00+09:00"


class TestPipelineTimeline:
    def test_pipeline_timeline_endpoint(self, client, db_path):
        """타임라인 엔드포인트 기본 동작."""
        r = client.get("/api/pipeline/timeline")
        assert r.status_code == 200
        data = r.json()
        assert "events" in data
        assert isinstance(data["events"], list)

    def test_pipeline_timeline_with_data(self, client, db_path):
        """이벤트 데이터 있을 때 타임라인 확인."""
        _seed_pipeline_events_for_pipeline(db_path)

        r = client.get("/api/pipeline/timeline")
        assert r.status_code == 200
        data = r.json()
        assert len(data["events"]) == 3

    def test_pipeline_timeline_filter_by_step(self, client, db_path):
        """스텝별 필터링."""
        _seed_pipeline_events_for_pipeline(db_path)

        r = client.get("/api/pipeline/timeline?step=collect")
        assert r.status_code == 200
        data = r.json()
        assert len(data["events"]) == 1
        assert data["events"][0]["step"] == "collect"

    def test_pipeline_timeline_filters_any_journal_step(self, client, db_path):
        """스테이지와 도메인 스텝 모두로 거른다 (#1785).

        정적 허용 목록이 레거시 6-step 이던 동안 `analyze`·`consensus`·`alpha_report` 는 이벤트가
        있는데도 400 이었고, 아무도 안 쓰는 `classify` 는 통과했다.
        """
        from nuri.core.events import emit_event

        for step in ("analyze", "consensus", "alpha_report", "recommend"):
            emit_event("step_completed", step=step, db_path=db_path)

        for step in ("analyze", "consensus", "alpha_report", "recommend"):
            r = client.get(f"/api/pipeline/timeline?step={step}")
            assert r.status_code == 200, step
            assert [e["step"] for e in r.json()["events"]] == [step]

        r = client.get("/api/pipeline/timeline?step=classify")
        assert r.status_code == 200
        assert r.json()["events"] == []

    def test_pipeline_timeline_limit(self, client, db_path):
        """limit 파라미터 동작 확인."""
        _seed_pipeline_events_for_pipeline(db_path)

        r = client.get("/api/pipeline/timeline?limit=2")
        assert r.status_code == 200
        data = r.json()
        assert len(data["events"]) == 2


class TestNoRunEndpoint:
    """대시보드는 스테이지를 실행하지 않는다 (#1778).

    예전 `POST /api/pipeline/{step}/run` 은 레거시 6-step 이름만 받아 라이브 스테이지
    (analyze·consensus·decide)는 400 이었고, collect 는 아무것도 안 하고 성공 이벤트를
    남겼다. 실제 잡에 붙이면 같은 날 재실행이 그날의 추천·결정 행을 덮어쓴다 — 실행은
    스케줄러 몫이다. 다시 붙일 거면 그 문제부터 풀 것.
    """

    @pytest.mark.parametrize(
        "step", ["collect", "analyze", "consensus", "decide", "track", "validate", "classify", "diagnose"]
    )
    def test_stages_cannot_be_run_from_the_api(self, client, db_path, step):
        r = client.post(f"/api/pipeline/{step}/run")
        assert r.status_code == 404


class TestFreshness:
    def test_freshness_endpoint(self, client, db_path):
        """신선도 엔드포인트 기본 동작."""
        r = client.get("/api/freshness")
        assert r.status_code == 200
        data = r.json()
        assert "details" in data
        assert "pass" in data
        assert "warn" in data
        assert "fail" in data

    def test_freshness_with_data(self, client, db_path):
        """데이터 있을 때 신선도 확인."""
        _seed_prices_for_pipeline(db_path)

        r = client.get("/api/freshness")
        assert r.status_code == 200
        data = r.json()

        prices_detail = next((d for d in data["details"] if d["key"] == "prices"), None)
        assert prices_detail is not None
        assert prices_detail["status"] == "PASS"

    def test_freshness_empty_table(self, client, db_path):
        """빈 테이블 → FAIL 상태."""
        r = client.get("/api/freshness")
        assert r.status_code == 200
        data = r.json()

        prices_detail = next((d for d in data["details"] if d["key"] == "prices"), None)
        assert prices_detail is not None
        assert prices_detail["status"] == "FAIL"


class TestCoreEvents:
    """nuri.core.events 모듈 직접 테스트."""

    def test_emit_event(self, db_path):
        """이벤트 기록 + 조회."""
        from nuri.core.events import emit_event, get_timeline

        event_id = emit_event("step_success", step="collect", duration_ms=5000, db_path=db_path)
        assert event_id is not None
        assert event_id > 0

        events = get_timeline(db_path=db_path)
        assert len(events) == 1
        assert events[0]["step"] == "collect"
        assert events[0]["event_type"] == "step_success"

    def test_emit_event_with_payload(self, db_path):
        """payload 포함 이벤트."""
        from nuri.core.events import emit_event, get_timeline

        emit_event(
            "step_success",
            step="classify",
            payload={"regime": "bull_low_vol"},
            duration_ms=3200,
            record_count=1,
            db_path=db_path,
        )
        events = get_timeline(db_path=db_path)
        assert events[0]["payload"] is not None
        # payload는 이미 dict로 반환되거나 JSON string — 둘 다 대응
        payload = events[0]["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        assert payload["regime"] == "bull_low_vol"

    def test_get_pipeline_status(self, db_path):
        """파이프라인 상태 조회."""
        from nuri.core.events import emit_event, get_pipeline_status

        emit_event("step_success", step="collect", duration_ms=5000, db_path=db_path)
        emit_event("step_failed", step="decide", duration_ms=60000, db_path=db_path)

        status = get_pipeline_status(db_path=db_path)
        # step_success 는 API 수동 실행의 레거시 철자 — completed 로 매핑된다 (#921)
        assert status["collect"]["status"] == "completed"
        assert status["decide"]["status"] == "failed"
        assert status["analyze"]["status"] == "unknown"

    def test_get_timeline_filter(self, db_path):
        """스텝별 필터링."""
        from nuri.core.events import emit_event, get_timeline

        emit_event("step_success", step="collect", db_path=db_path)
        emit_event("step_success", step="classify", db_path=db_path)

        all_events = get_timeline(db_path=db_path)
        assert len(all_events) == 2

        collect_only = get_timeline(step="collect", db_path=db_path)
        assert len(collect_only) == 1


class TestCoreFreshness:
    """nuri.core.freshness 모듈 직접 테스트 — Dagster PASS/WARN/FAIL 패턴."""

    def test_check_freshness_no_data(self, db_path):
        """데이터 없는 정책 → FAIL (데이터 없음)."""
        from nuri.core.freshness import check_freshness

        result = check_freshness("prices", db_path=db_path)
        assert result["status"] == "FAIL"
        assert result["key"] == "prices"

    def test_check_freshness_with_data(self, db_path):
        """오늘 SPY 데이터 → PASS."""
        from nuri.core.db import get_db
        from nuri.core.freshness import check_freshness

        today = today_kst()
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO prices (ticker, date, close) VALUES (?, ?, ?)",
                ("SPY", today, 580.0),
            )

        result = check_freshness("prices", db_path=db_path)
        assert result["status"] == "PASS"

    def test_check_freshness_old_data(self, db_path):
        """오래된 데이터 → FAIL."""
        from nuri.core.db import get_db
        from nuri.core.freshness import check_freshness

        old_date = (kst_now().replace(tzinfo=None) - timedelta(days=5)).strftime("%Y-%m-%d")
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO prices (ticker, date, close) VALUES (?, ?, ?)",
                ("SPY", old_date, 580.0),
            )

        result = check_freshness("prices", db_path=db_path)
        assert result["status"] == "FAIL"

    def test_check_freshness_unknown_key(self, db_path):
        """등록되지 않은 정책 키 → KeyError."""
        import pytest as pt

        from nuri.core.freshness import check_freshness

        with pt.raises(KeyError):
            check_freshness("nonexistent_key", db_path=db_path)

    def test_check_all_freshness(self, db_path):
        """전체 신선도 → 5개 정책 포함."""
        from nuri.core.freshness import FRESHNESS_POLICIES, check_all_freshness

        results = check_all_freshness(db_path=db_path)
        assert len(results) == len(FRESHNESS_POLICIES)
        keys = [r["key"] for r in results]
        assert "prices" in keys
        assert "macro_vix" in keys

    def test_get_freshness_summary(self, db_path):
        """요약 카운트 검증."""
        from nuri.core.freshness import FRESHNESS_POLICIES, get_freshness_summary

        result = get_freshness_summary(db_path=db_path)
        assert "details" in result
        assert "pass" in result
        assert "warn" in result
        assert "fail" in result
        # 빈 DB → 모두 FAIL
        assert result["fail"] == len(FRESHNESS_POLICIES)


class TestSchedulerHealth:
    def test_no_heartbeat_file(self, client, monkeypatch):
        """heartbeat 파일 없으면 unknown."""
        import nuri.api.routes.pipeline as pipe_mod

        monkeypatch.setattr(pipe_mod, "_HEARTBEAT_PATH", Path("/nonexistent/.hb"))
        resp = client.get("/api/scheduler/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "unknown"

    def test_heartbeat_fresh(self, client, tmp_path, monkeypatch):
        """최근 heartbeat → ok."""
        import nuri.api.routes.pipeline as pipe_mod

        hb = tmp_path / ".hb"
        hb.write_text(kst_now().strftime("%Y-%m-%dT%H:%M:%S"))
        monkeypatch.setattr(pipe_mod, "_HEARTBEAT_PATH", hb)
        resp = client.get("/api/scheduler/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["age_seconds"] < 10

    def test_heartbeat_stale(self, client, tmp_path, monkeypatch):
        """오래된 heartbeat → stale."""
        import nuri.api.routes.pipeline as pipe_mod

        hb = tmp_path / ".hb"
        old = (kst_now().replace(tzinfo=None) - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S")
        hb.write_text(old)
        monkeypatch.setattr(pipe_mod, "_HEARTBEAT_PATH", hb)
        resp = client.get("/api/scheduler/health")
        assert resp.json()["status"] == "stale"

    def test_heartbeat_corrupt(self, client, tmp_path, monkeypatch):
        """손상된 heartbeat → error."""
        import nuri.api.routes.pipeline as pipe_mod

        hb = tmp_path / ".hb"
        hb.write_text("not-a-date")
        monkeypatch.setattr(pipe_mod, "_HEARTBEAT_PATH", hb)
        resp = client.get("/api/scheduler/health")
        assert resp.json()["status"] == "error"


class TestWriteHeartbeat:
    def test_creates_file(self, tmp_path, monkeypatch):
        """_write_heartbeat가 파일 생성."""
        import nuri.scheduler as sched

        monkeypatch.setattr(sched, "HEARTBEAT_PATH", tmp_path / ".hb")
        sched._write_heartbeat()
        assert (tmp_path / ".hb").exists()


class TestPipelineHeartbeatPath:
    def test_get_heartbeat_path_none_falls_back(self, monkeypatch):
        """_HEARTBEAT_PATH=None → derive from __file__ (lines 21-22)."""
        import nuri.api.routes.pipeline as pipe_mod

        monkeypatch.setattr(pipe_mod, "_HEARTBEAT_PATH", None)
        path = pipe_mod._get_heartbeat_path()
        assert "data" in str(path)
        assert ".scheduler_heartbeat" in str(path)


class TestDeliveryHistory:
    path = "/api/pipeline/deliveries"

    def test_lookup_is_filtered_private_and_shows_attempts_in_kst(self, client, db_path):
        from urllib.parse import quote

        key = "decision:합성-표본"
        with get_db(db_path) as conn:
            row = conn.execute(
                """INSERT INTO discord_outbox
                   (channel, payload_json, dedupe_key, last_error, attempt_count, status, created_at, scheduled_for)
                   VALUES ('brief', '{"private":"payload-marker"}', ?, 'error-marker', 2, 'delivery_unknown',
                           '2026-11-30 16:15:00', 'invalid-private-value')""",
                (key,),
            ).lastrowid
            assert row is not None
            conn.executemany(
                """INSERT INTO discord_outbox_attempts(outbox_id, attempt, claimed_at, started_at, finished_at, outcome)
                   VALUES (?, ?, '2026-11-30 16:16:00', ?, '2026-11-30 16:18:00', ?)""",
                [(row, 1, None, "released"), (row, 2, "2026-11-30 16:17:00", "delivery_unknown")],
            )
            conn.execute("INSERT INTO discord_outbox(channel, payload_json) VALUES ('ops', '{}')")

        params = {"outbox_id": row, "channel": "brief", "status": "delivery_unknown", "limit": 1}
        response = client.get(self.path, params=params, headers={"X-Outbox-Key": quote(key)})
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
        data = response.json()
        assert data["count"] == 1
        item = data["deliveries"][0]
        assert set(item) == {
            "id",
            "channel",
            "status",
            "priority",
            "created_at",
            "scheduled_for",
            "expires_at",
            "sent_at",
            "attempt_count",
            "attempts",
        }
        assert (item["id"], item["created_at"], item["scheduled_for"], item["sent_at"]) == (
            row,
            "2026-12-01T01:15:00+09:00",
            None,
            None,
        )
        assert [(a["attempt"], a["outcome"], a["started_at"]) for a in item["attempts"]] == [
            (1, "released", None),
            (2, "delivery_unknown", "2026-12-01T01:17:00+09:00"),
        ]
        assert all(
            set(a) == {"attempt", "outcome", "claimed_at", "started_at", "finished_at"} for a in item["attempts"]
        )
        for marker in ("payload-marker", "error-marker", "invalid-private-value", key):
            assert marker not in response.text
        for changed in ({"channel": "ops"}, {"status": "sent"}, {"outbox_id": row + 1}):
            assert (
                client.get(self.path, params=params | changed, headers={"X-Outbox-Key": quote(key)}).json()["count"]
                == 0
            )
        assert client.get(self.path, headers={"X-Outbox-Key": "different-key"}).json() == {"count": 0, "deliveries": []}
        assert client.get(self.path, params={"limit": 1}).json()["deliveries"][0]["channel"] == "ops"

    def test_invalid_lookup_and_unavailable_ledger(self, client, monkeypatch):
        from nuri.core.db import DatabaseError, discord_outbox_ops

        for bad in ({"limit": 101}, {"status": "ok"}, {"channel": "somewhere"}, {"outbox_id": 2**63}):
            assert client.get(self.path, params=bad).status_code == 422
        response = client.get(self.path, headers={"X-Outbox-Key": "s" * 4097})
        assert response.status_code == 400
        assert "sss" not in response.text

        def unavailable(**kwargs):
            raise DatabaseError("private-diagnostic")

        monkeypatch.setattr(discord_outbox_ops, "list_outbox_deliveries", unavailable)
        response = client.get(self.path)
        assert response.status_code == 503
        assert "private-diagnostic" not in response.text
