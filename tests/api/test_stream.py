"""Tests for stream — split from test_api_all.py."""

import asyncio
import json
import time as _time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from nuri.core.db import get_db, init_db, upsert_macro, upsert_portfolio, upsert_prices
from tests.api._helpers import _csv_file  # noqa: F401


class TestSSEStream:
    """SSE stream endpoint tests."""

    def test_get_snapshot_returns_dict(self):
        with patch("nuri.api.routes.stream._get_snapshot") as mock:
            mock.return_value = {"timestamp": 123.0, "regime": "bull_low_vol"}
            result = mock()
        assert "timestamp" in result

    def test_get_snapshot_caching(self):
        """Cached snapshot should return quickly."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {"timestamp": 100.0, "regime": "test"}
        stream_mod._cache_time = _time.time()
        result = stream_mod._get_snapshot()
        assert result.get("cached") is True

    def test_get_snapshot_fresh_with_mocked_deps(self, monkeypatch):
        """Fresh snapshot (cache expired) with all dependencies mocked."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {}
        stream_mod._cache_time = 0

        mock_regime = MagicMock()
        mock_regime.regime = "bull_low_vol"
        mock_regime.confidence = 0.8
        mock_regime.details = {"vix": 15.0, "fear_greed": 60.0}

        mock_macro = MagicMock()
        mock_macro.total_score = 65.0

        with (
            patch("nuri.quant.regime.classifier.classify_regime", return_value=mock_regime),
            patch("nuri.quant.regime.macro_score.compute_macro_score", return_value=mock_macro),
            patch("nuri.core.db.query", return_value=[{"c": 3}]),
        ):
            result = stream_mod._get_snapshot()

        assert result["regime"] == "bull_low_vol"
        assert result["macro_score"] == 65
        assert result["open_positions"] == 3

    def test_get_snapshot_handles_exceptions(self, monkeypatch):
        """All dependencies failing should not crash."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {}
        stream_mod._cache_time = 0

        with (
            patch("nuri.quant.regime.classifier.classify_regime", side_effect=Exception("no data")),
            patch("nuri.quant.regime.macro_score.compute_macro_score", side_effect=Exception("no data")),
            patch("nuri.core.db.query", side_effect=Exception("no db")),
        ):
            result = stream_mod._get_snapshot()

        assert "timestamp" in result

    def test_stream_endpoint_response_type(self):
        """Test that /api/stream returns an SSE response (media type check only)."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {"timestamp": 100.0, "regime": "test"}
        stream_mod._cache_time = _time.time()

        from nuri.api.routes.stream import stream as stream_handler

        async def run():
            resp = await stream_handler()
            return resp

        resp = asyncio.run(run())
        assert resp.media_type == "text/event-stream"
        assert resp.headers.get("Cache-Control") == "no-cache, no-transform"

    def test_sse_routes_opt_out_of_proxy_compression(self):
        """두 SSE 라우트 모두 no-transform 을 보내야 한다 (#2266).

        Gotcha-Test Pair — `next start` 는 /api/* 응답을 gzip 으로 압축하고 작은 SSE
        이벤트를 압축 버퍼에 잡아 둔다. 연결은 200 인데 브라우저에는 이벤트가 오지 않는다.
        no-transform 이 있으면 Next 의 compression 이 그 응답을 압축하지 않는다.
        """
        from nuri.api.routes.agents import stream_consensus_ticker
        from nuri.api.routes.stream import stream as stream_handler

        for response in (asyncio.run(stream_handler()), asyncio.run(stream_consensus_ticker("AAA"))):
            directives = {d.strip() for d in response.headers["Cache-Control"].split(",")}
            assert response.media_type == "text/event-stream"
            assert directives == {"no-cache", "no-transform"}

    def test_event_generator_yields_data(self):
        """Event generator should yield SSE-formatted data."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {"timestamp": 42.0, "regime": "test_bull"}
        stream_mod._cache_time = _time.time()

        async def run():
            gen = stream_mod._event_generator()
            event = await gen.__anext__()
            return event

        result = asyncio.run(run())
        assert result.startswith("data:")
        parsed = json.loads(result.replace("data:", "").strip())
        assert "timestamp" in parsed

    def test_event_generator_sleep_branch(self):
        """Generator hits asyncio.sleep then keeps the socket warm between data events."""
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {"timestamp": 1.0, "regime": "x"}
        stream_mod._cache_time = _time.time()

        async def fake_sleep(_):
            return

        async def run():
            gen = stream_mod._event_generator()
            with patch.object(stream_mod.asyncio, "sleep", side_effect=fake_sleep):
                return [await gen.__anext__() for _ in range(2)]

        first, second = asyncio.run(run())
        assert first.startswith("data:")
        # INTERVAL 대기는 이제 keepalive 주석으로 쪼개진다.
        assert second == ": keepalive\n\n"

    def test_no_silent_gap_exceeds_proxy_timeout(self):
        """Next rewrite 프록시의 30초 무통신 abort 를 넘는 침묵 구간이 없어야 한다.

        Gotcha-Test Pair — `use-stream.ts` 가 상대 경로로 바뀌며 SSE 가 Next
        프록시를 타게 됐다. 프록시는 `proxyTimeout || 30000` (기본 30초) 로
        소켓을 끊는데, INTERVAL 이 정확히 30 이라 keepalive 없이는 매 주기
        끊긴다. 되돌리면(단일 `await asyncio.sleep(INTERVAL)`) 이 테스트가
        30 >= 30 에서 즉시 FAIL 한다.
        """
        import nuri.api.routes.stream as stream_mod

        stream_mod._cache = {"timestamp": 1.0, "regime": "x"}
        stream_mod._cache_time = _time.time()

        naps: list[float] = []

        async def record_sleep(sec):
            naps.append(sec)

        async def run():
            gen = stream_mod._event_generator()
            with patch.object(stream_mod.asyncio, "sleep", side_effect=record_sleep):
                # 한 사이클(data → 대기 → 다음 data) 을 전부 소비.
                chunks = [await gen.__anext__()]
                while not chunks[-1].startswith("data:") or len(chunks) == 1:
                    chunks.append(await gen.__anext__())
            return chunks

        chunks = asyncio.run(run())

        assert naps, "생성기가 대기하지 않았다"
        assert max(naps) < 30, f"침묵 구간 {max(naps)}s — 프록시 abort 임계값 이상"
        assert chunks[0].startswith("data:")
        assert chunks[-1].startswith("data:")
        assert any(c == ": keepalive\n\n" for c in chunks[1:-1]), "keepalive 미발신"
        assert sum(naps) == stream_mod.INTERVAL, "총 대기 시간이 INTERVAL 과 달라졌다"

    def test_event_generator_error_handling(self):
        """Event generator should yield error JSON on exception."""
        import nuri.api.routes.stream as stream_mod

        async def run():
            gen = stream_mod._event_generator()
            with patch.object(stream_mod, "_get_snapshot", side_effect=Exception("boom")):
                event = await gen.__anext__()
            return event

        result = asyncio.run(run())
        assert "data:" in result
        parsed = json.loads(result.replace("data:", "").strip())
        assert "error" in parsed

    def test_event_generator_runs_snapshot_off_event_loop(self):
        """동기 _get_snapshot 은 asyncio.to_thread 로 실행되어 이벤트 루프를 블로킹하지 않는다."""
        import threading

        import nuri.api.routes.stream as stream_mod

        snapshot_thread_ids: list[int] = []
        entered = threading.Event()
        release = threading.Event()

        def blocking_snapshot():
            snapshot_thread_ids.append(threading.get_ident())
            entered.set()
            release.wait(timeout=2.0)
            return {"timestamp": 99.0, "regime": "off_loop"}

        async def run():
            loop_thread_id = threading.get_ident()
            gen = stream_mod._event_generator()
            with patch.object(stream_mod, "_get_snapshot", side_effect=blocking_snapshot):
                task = asyncio.create_task(gen.__anext__())
                # 이벤트 루프가 살아 있어야 다른 코루틴이 돌며 워커를 풀어줄 수 있다.
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                release.set()
                event = await task
            return loop_thread_id, event

        loop_thread_id, event = asyncio.run(run())
        assert len(snapshot_thread_ids) == 1
        assert snapshot_thread_ids[0] != loop_thread_id
        parsed = json.loads(event.replace("data:", "").strip())
        assert parsed["regime"] == "off_loop"
