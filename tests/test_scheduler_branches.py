"""Branch coverage tests for nuri.scheduler — fills gaps not covered by test_scheduler.py.

Targets:
- _configure_logging OSError on mkdir (lines 56-58, read-only FS)
- _run_collector branches: macro_news (111-113), kis_analyst_opinion (119-121),
  holdings_monitor (165-169)
- _run_premarket_brief success+error (182-187)
- _run_brief_audit success+error (227-237)
- _run_channel_dispatcher success/skipped/error (245-258)
- _run_held_add_shadow success+error (287-329)
- _run_outbox_watchdog healthy/breach/error (319-329)
- _write_heartbeat exception swallow (455-456)
- main shutdown handler (545-547)
- __main__ guard (558)
"""

# cspell:ignore sandboxed

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# ─────────────────────────────────────────────
# _configure_logging branches
# ─────────────────────────────────────────────


class TestConfigureLoggingReadOnlyFS:
    """Lines 54-58: OSError on mkdir (read-only FS) keeps console-only logging."""

    def test_oserror_on_mkdir_returns_without_handler(self, tmp_path, monkeypatch):
        """When `log_dir.mkdir(...)` raises OSError, _configure_logging must return
        early — no RotatingFileHandler attached. Covers lines 55-58 (the try/except
        OSError -> return branch).
        """
        import importlib
        import logging
        import logging.handlers

        # Set env var so we hit the file-handler path, but force mkdir to raise.
        monkeypatch.setenv("NURI_SCHEDULER_LOG_DIR", str(tmp_path / "ro"))
        monkeypatch.delenv("NURI_SCHEDULER_LOG_DISABLE_FILE", raising=False)

        # Patch Path.mkdir at the class level so the call inside _configure_logging
        # raises OSError (simulates read-only filesystem / sandboxed CI).
        from pathlib import Path as _Path

        original_mkdir = _Path.mkdir

        def boom(self, *a, **kw):
            if str(self).startswith(str(tmp_path / "ro")):
                raise OSError("read-only fs")
            return original_mkdir(self, *a, **kw)

        monkeypatch.setattr(_Path, "mkdir", boom)

        # Snapshot existing handlers BEFORE reload to avoid false positives from
        # earlier tests' RotatingFileHandlers.
        root = logging.getLogger()
        before = {id(h) for h in root.handlers}

        import nuri.scheduler

        importlib.reload(nuri.scheduler)
        try:
            new_rotating = [
                h for h in root.handlers if isinstance(h, logging.handlers.RotatingFileHandler) and id(h) not in before
            ]
            # The early return on OSError means no NEW rotating handler was attached.
            assert new_rotating == [], (
                f"OSError on mkdir must short-circuit before RotatingFileHandler "
                f"attach (got {len(new_rotating)} new handler(s))"
            )
        finally:
            for h in list(root.handlers):
                if isinstance(h, logging.handlers.RotatingFileHandler) and id(h) not in before:
                    h.close()
                    root.removeHandler(h)


# ─────────────────────────────────────────────
# _run_collector — uncovered name branches
# ─────────────────────────────────────────────


class TestRunCollectorRemainingBranches:
    """Cover collector dispatch branches not exercised in test_scheduler.py."""

    def test_macro_news_dispatch(self):
        """Lines 110-113: macro_news → MacroNewsCollector.run()."""
        from nuri.scheduler import _run_collector

        mock_collector = MagicMock()
        with patch("nuri.collectors.macro_news.MacroNewsCollector", return_value=mock_collector):
            _run_collector("macro_news")
        # The behavior under test: dispatch routes to the run() method exactly once.
        mock_collector.run.assert_called_once_with()

    def test_kis_analyst_opinion_dispatch(self):
        """Lines 118-121: kis_analyst_opinion → KISAnalystOpinionCollector.run()."""
        from nuri.scheduler import _run_collector

        mock_collector = MagicMock()
        with patch(
            "nuri.collectors.kis_analyst_opinion.KISAnalystOpinionCollector",
            return_value=mock_collector,
        ):
            _run_collector("kis_analyst_opinion")
        mock_collector.run.assert_called_once_with()

    def test_holdings_monitor_dispatch_logs_summary(self, caplog):
        """Lines 161-171: holdings_monitor → run_monitor() + send_alerts(summary).

        The branch must:
          1) call run_monitor() once
          2) pass its return into send_alerts() once
          3) emit an INFO log containing the 3 counters (n_holdings, n_alerted, sent)
        Revert (e.g. dropping send_alerts) → counters wrong → log assert fails.
        """
        import logging

        from nuri.scheduler import _run_collector

        summary = SimpleNamespace(n_holdings=7, n_alerted=2)  # arbitrary distinct ints
        mock_run_monitor = MagicMock(return_value=summary)
        mock_send_alerts = MagicMock(return_value=2)  # 2 alerts surfaced

        with (
            patch("nuri.trading.recommend.holdings_monitor.run_monitor", mock_run_monitor),
            patch(
                "nuri.trading.recommend.holdings_monitor.send_alerts",
                mock_send_alerts,
            ),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_collector("holdings_monitor")

        mock_run_monitor.assert_called_once_with()
        mock_send_alerts.assert_called_once_with(summary)
        # Confirm the formatted log line contains all 3 distinct counters
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "7" in msgs and "2" in msgs and "holdings_monitor" in msgs


# ─────────────────────────────────────────────
# _run_premarket_brief
# ─────────────────────────────────────────────


class TestRunPremarketBrief:
    """Lines 176-187."""

    def test_success_calls_brief_main_with_empty_argv(self):
        """Line 185: brief_main([]) — empty list, not None."""
        from nuri.scheduler import _run_premarket_brief

        mock_brief = MagicMock()
        with patch("nuri.alerts.premarket_brief.main", mock_brief):
            _run_premarket_brief()
        mock_brief.assert_called_once_with([])

    def test_exception_swallowed(self, caplog):
        """Lines 186-187: exception inside brief_main must NOT propagate.

        Scheduler must keep running even if pre-market brief fails (DST switch,
        module import failure). Verify the error is logged at ERROR level.
        """
        import logging

        from nuri.scheduler import _run_premarket_brief

        with (
            patch("nuri.alerts.premarket_brief.main", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_premarket_brief()  # MUST NOT raise

        assert any("premarket_brief" in r.getMessage() for r in caplog.records), (
            "Failure must be logged with the [premarket_brief] tag"
        )


# ─────────────────────────────────────────────
# _run_brief_audit
# ─────────────────────────────────────────────


class TestRunBriefAudit:
    """Lines 220-237."""

    def test_success_logs_three_counters(self, caplog):
        """Lines 227-235: BriefAuditor().run({hours:24}) → log decisions/found/emitted."""
        import logging

        from nuri.scheduler import _run_brief_audit

        result = SimpleNamespace(output={"decisions_audited": 9, "issues_found": 3, "issues_emitted": 1})
        mock_auditor_cls = MagicMock()
        mock_auditor_cls.return_value.run.return_value = result

        with (
            patch(
                "nuri.agents.actors.brief_auditor.BriefAuditor",
                mock_auditor_cls,
            ),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_brief_audit()

        # Verify run() called with the hours=24 contract (locked by docstring)
        mock_auditor_cls.return_value.run.assert_called_once_with({"hours": 24})
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "decisions=9" in msgs and "found=3" in msgs and "emitted=1" in msgs

    def test_exception_swallowed(self, caplog):
        """Lines 236-237: exception → ERROR log, no raise."""
        import logging

        from nuri.scheduler import _run_brief_audit

        with (
            patch(
                "nuri.agents.actors.brief_auditor.BriefAuditor",
                side_effect=RuntimeError("brief boom"),
            ),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_brief_audit()  # must not raise

        assert any("brief_audit" in r.getMessage() for r in caplog.records)


# ─────────────────────────────────────────────
# _run_channel_dispatcher
# ─────────────────────────────────────────────


class TestRunChannelDispatcher:
    """Lines 240-258 — 3 paths: skipped / sent / error."""

    def test_skipped_path_logs_skip_reason(self, caplog):
        """Lines 250-251: when output has 'skipped' key — log skipped reason only."""
        import logging

        from nuri.scheduler import _run_channel_dispatcher

        result = SimpleNamespace(outcome="pass", output={"skipped": "quiet_period"})
        mock_disp_cls = MagicMock()
        mock_disp_cls.return_value.run.return_value = result

        with (
            patch(
                "nuri.agents.actors.channel_dispatcher.ChannelDispatcher",
                mock_disp_cls,
            ),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_channel_dispatcher("brief")

        mock_disp_cls.return_value.run.assert_called_once_with({"channel": "brief"})
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "skipped=quiet_period" in msgs and "dispatcher:brief" in msgs

    def test_sent_path_logs_claimed_sent_http(self, caplog):
        """Lines 252-256: success path logs claimed_n / marked_sent_n / http_status."""
        import logging

        from nuri.scheduler import _run_channel_dispatcher

        result = SimpleNamespace(outcome="pass", output={"claimed_n": 4, "marked_sent_n": 4, "http_status": 200})
        mock_disp_cls = MagicMock()
        mock_disp_cls.return_value.run.return_value = result

        with (
            patch(
                "nuri.agents.actors.channel_dispatcher.ChannelDispatcher",
                mock_disp_cls,
            ),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_channel_dispatcher("ops")

        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "claimed=4" in msgs and "sent=4" in msgs and "http=200" in msgs

    def test_uncertain_delivery_logs_only_state_and_reference(self, caplog):
        from nuri.scheduler import _run_channel_dispatcher

        result = SimpleNamespace(
            outcome="warn",
            output={
                "delivery_state": "delivery_unknown",
                "outbox_ids": [321],
                "error": "private detail",
            },
        )
        with patch("nuri.agents.actors.channel_dispatcher.ChannelDispatcher.run", return_value=result):
            _run_channel_dispatcher("brief")
        assert "state=delivery_unknown outbox_ids=[321]" in caplog.text
        assert "private detail" not in caplog.text

    def test_exception_swallowed(self, caplog):
        """Lines 257-258: exception inside dispatcher must not propagate."""
        import logging

        from nuri.scheduler import _run_channel_dispatcher

        with (
            patch(
                "nuri.agents.actors.channel_dispatcher.ChannelDispatcher",
                side_effect=RuntimeError("disp fail"),
            ),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_channel_dispatcher("incidents")

        assert any("dispatcher:incidents" in r.getMessage() for r in caplog.records)


# ─────────────────────────────────────────────
# _run_held_add_shadow
# ─────────────────────────────────────────────


class TestRunHeldAddShadow:
    """Lines 261-314 — provider construction + emit_held_add_shadow + log."""

    def test_success_routes_providers_and_logs_counts(self, caplog):
        """Lines 272-312: providers built from collectors, passed into emit_held_add_shadow,
        n_emit/n_skip/shadow_mode logged.

        The behavioral lock here: the score provider hands `held_add` the emitter's
        **fused 0-100 score**, not `composite * 100` (#1111). The gates it feeds are
        75/75/80, which are numbers on the fused scale (`quality_bar.base_threshold: 70`
        lives on the same one). Raw composite tops out around 0.73, so on that scale the
        gates were unreachable — zero rows in `factors` have ever had
        `composite_score >= 0.75`.
        """
        import logging

        from nuri.scheduler import _run_held_add_shadow

        # Snapshot returned by buy_candidate_emitter helpers
        factors = {"AAA": {"composite": 0.42}}
        rsi_map = {"AAA": 65.0}
        # ret_5d 는 퍼센트 단위다 (`sector_momentum_min: 5` 가 같은 값을 읽는다).
        # 0.03 은 3% 가 아니라 0.03% 이지만, 이 픽스처가 잠그는 건 배선이지 단위가 아니다.
        prices = {"AAA": {"ret_5d": 0.03}}  # sector_mom proxy 로도 그대로 흐른다

        # Capture the providers passed into emit_held_add_shadow
        captured: dict = {}

        def fake_emit(*, score_provider, rsi_provider, regime_provider, sector_mom_provider):
            captured["score"] = score_provider("AAA")
            captured["rsi"] = rsi_provider("AAA")
            captured["regime"] = regime_provider()
            captured["sector_mom"] = sector_mom_provider("AAA")
            return SimpleNamespace(
                candidates=["AAA", "BBB"],  # 2 emit
                # 실제 반환은 dict["ticker@account" → reason] 이다. list 로 두면
                # 사유 집계 코드가 mock 에서만 죽고(테스트는 통과) 프로덕션 형상과
                # 어긋난 채 남는다 — mock 형상은 실제와 같아야 한다.
                skipped={"CCC@acct": "no mode triggered"},  # 1 skip
                shadow_mode=True,
                shadow_mode_until="2026-12-31",
            )

        with (
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_factor_scores",
                return_value=factors,
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_rsi_snapshot",
                return_value=rsi_map,
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_price_signals",
                return_value=prices,
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_regime",
                return_value=("BULL", 18.5),
            ),
            patch(
                "nuri.trading.recommend.held_add.emit_held_add_shadow",
                side_effect=fake_emit,
            ),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_held_add_shadow()

        # Behavioral assertions: providers wired correctly.
        #
        # 42.0 (= composite × 100) 이 아니라 융합 점수를 기대한다. 성분별로:
        #   factor    0.42 → 42.00 × 0.40 = 16.8000
        #   momentum  50 + 0.03×5 = 50.15 × 0.25 = 12.5375
        #   rsi       65 → 70 + 15×0.67 = 80.05 × 0.15 = 12.0075
        #   breakout  없음 → 70.00 × 0.20 = 14.0000
        #                                   ─────────
        #                                     55.3450
        # 합계만 잠그면 성분 하나가 틀려도 다른 하나가 상쇄해 통과할 수 있어 성분을 적어둔다.
        assert captured["score"] == pytest.approx(55.345), (
            "score provider 가 emitter 의 융합 0-100 점수를 넘겨야 한다 (#1111)"
        )
        assert captured["score"] != pytest.approx(42.0), "raw composite×100 척도로 되돌아갔다"
        assert captured["rsi"] == 65.0
        assert captured["regime"] == ("BULL", 18.5)
        # sector_mom proxy = ret_5d (line 299)
        assert captured["sector_mom"] == pytest.approx(0.03)

        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "held_add_shadow" in msgs
        assert "2건 emit" in msgs and "1건 skip" in msgs
        assert "shadow=True" in msgs

    def test_score_provider_handles_missing_factor(self):
        """팩터 행이 없는 티커는 0.0 — 중립이 아니라 **평가 불가** 다 (#1111).

        `_score_ticker` 는 결측 소스를 중립 50 으로 메운다. 신규 후보 채점에서는 맞는
        규약이지만(부분 데이터가 후보를 막지 않게), held_add 는 이미 가진 포지션에
        자본을 더 넣는 결정이라 "모른다" 를 중립으로 치면 안 된다. 그대로 통과시켰다면
        팩터가 하나도 없는 종목이 54.0 을 받는다.
        """
        from nuri.scheduler import _run_held_add_shadow

        captured: dict = {}

        def fake_emit(*, score_provider, **_):
            captured["unknown"] = score_provider("UNKNOWN")
            return SimpleNamespace(candidates=[], skipped=[], shadow_mode=True, shadow_mode_until=None)

        with (
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_factor_scores",
                return_value={},  # no entry for UNKNOWN
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_rsi_snapshot",
                return_value={},
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_price_signals",
                return_value={},
            ),
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_regime",
                return_value=("FLAT", 22.0),
            ),
            patch(
                "nuri.trading.recommend.held_add.emit_held_add_shadow",
                side_effect=fake_emit,
            ),
        ):
            _run_held_add_shadow()

        assert captured["unknown"] == 0.0, "팩터 없는 티커가 중립 점수를 받았다"

    def _seed(self, factors_date, prices_date="2026-08-20"):
        from nuri.core.db import get_db

        with get_db() as conn:
            if prices_date:
                conn.execute(
                    "INSERT INTO prices (ticker, date, open, high, low, close, volume) "
                    "VALUES ('AAA', ?, 1, 1, 1, 1, 1)",
                    (prices_date,),
                )
            if factors_date:
                conn.execute(
                    "INSERT INTO factors (ticker, date, composite_score) VALUES ('AAA', ?, 0.5)",
                    (factors_date,),
                )

    def test_a_factor_snapshot_behind_prices_blocks_the_emit(self, caplog):
        """팩터가 가격보다 낡으면 emit 하지 않는다 (#1115, Codex P1).

        cron 을 factors(08:10) 뒤로 옮긴 것만으로는 부족하다 — 잡들은 독립 cron 이고 성공
        의존성이 없다. 스케줄러가 08:15 까지 죽어 있으면 factors 는 `misfire_grace_time=300`
        을 넘겨 드롭되는데 08:30 은 그대로 뜬다. 그러면 오늘 가격·오늘 RSI + **어제 팩터**
        라는, 존재한 적 없는 상태를 점수로 만든다. 시각은 확률을 낮출 뿐이라 여기서 막는다.
        """
        import logging

        from nuri.scheduler import _run_held_add_shadow

        self._seed(factors_date="2026-08-19", prices_date="2026-08-20")

        with caplog.at_level(logging.WARNING, logger="nuri.scheduler"):
            result = _run_held_add_shadow()

        assert result == 0
        assert "팩터가 가격보다 낡음" in " ".join(r.getMessage() for r in caplog.records)

    def test_factors_caught_up_to_prices_proceeds(self, caplog):
        """같은 날짜면 통과한다 — 위 테스트가 전부를 막는 걸로 통과하면 안 된다."""
        import logging

        from nuri.scheduler import _run_held_add_shadow

        self._seed(factors_date="2026-08-20", prices_date="2026-08-20")

        with caplog.at_level(logging.WARNING, logger="nuri.scheduler"):
            _run_held_add_shadow()

        assert "팩터가 가격보다 낡음" not in " ".join(r.getMessage() for r in caplog.records)

    def test_factors_missing_entirely_blocks_when_prices_exist(self):
        """팩터 행이 아예 없는데 가격은 있다 = 잡이 한 번도 안 돌았다. 막는다."""
        from nuri.scheduler import _run_held_add_shadow

        self._seed(factors_date=None, prices_date="2026-08-20")

        assert _run_held_add_shadow() == 0

    def test_exception_swallowed(self, caplog):
        """Lines 313-314: any exception inside the closure → ERROR log, not raise."""
        import logging

        from nuri.scheduler import _run_held_add_shadow

        with (
            patch(
                "nuri.trading.recommend.buy_candidate_emitter._get_factor_scores",
                side_effect=RuntimeError("factor fail"),
            ),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_held_add_shadow()  # must not raise

        assert any("held_add_shadow" in r.getMessage() for r in caplog.records)


# ─────────────────────────────────────────────
# _run_outbox_watchdog
# ─────────────────────────────────────────────


class TestRunOutboxWatchdog:
    """Lines 317-329."""

    def test_healthy_path_logs_healthy(self, caplog):
        """Lines 322-327: empty breaches → INFO 'healthy'."""
        import logging

        from nuri.scheduler import _run_outbox_watchdog

        result = SimpleNamespace(output={"breaches": []})
        mock_wd = MagicMock()
        mock_wd.return_value.run.return_value = result

        with (
            patch("nuri.agents.actors.outbox_watchdog.OutboxWatchdog", mock_wd),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_outbox_watchdog()

        mock_wd.return_value.run.assert_called_once_with({})
        msgs = " ".join(r.getMessage() for r in caplog.records)
        assert "healthy" in msgs and "outbox_watchdog" in msgs

    def test_breach_path_warns(self, caplog):
        """Lines 323-325: non-empty breaches → WARNING with count."""
        import logging

        from nuri.scheduler import _run_outbox_watchdog

        result = SimpleNamespace(output={"breaches": ["b1", "b2", "b3"]})
        mock_wd = MagicMock()
        mock_wd.return_value.run.return_value = result

        with (
            patch("nuri.agents.actors.outbox_watchdog.OutboxWatchdog", mock_wd),
            caplog.at_level(logging.WARNING, logger="nuri.scheduler"),
        ):
            _run_outbox_watchdog()

        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warns) == 1
        # 3 breaches → "3 breach"
        assert "3 breach" in warns[0].getMessage()

    def test_exception_swallowed(self, caplog):
        """Lines 328-329: exception → ERROR log, not raise."""
        import logging

        from nuri.scheduler import _run_outbox_watchdog

        with (
            patch(
                "nuri.agents.actors.outbox_watchdog.OutboxWatchdog",
                side_effect=RuntimeError("wd fail"),
            ),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_outbox_watchdog()  # must not raise

        assert any("outbox_watchdog" in r.getMessage() for r in caplog.records)


# ─────────────────────────────────────────────
# _write_heartbeat exception path
# ─────────────────────────────────────────────


class TestWriteHeartbeatException:
    """Lines 455-456: exception inside _write_heartbeat must be silently swallowed
    (the API health check should never crash the scheduler loop)."""

    def test_oserror_on_write_swallowed(self, tmp_path, monkeypatch):
        """write_text() raises → bare `pass` covers (no log, no raise)."""
        import nuri.scheduler as sched_mod

        # Point heartbeat to a directory we'll make unwritable via patching write_text
        monkeypatch.setattr(sched_mod, "HEARTBEAT_PATH", tmp_path / ".hb")

        from pathlib import Path as _Path

        original = _Path.write_text

        def boom(self, *a, **kw):
            if self == tmp_path / ".hb":
                raise OSError("disk full")
            return original(self, *a, **kw)

        monkeypatch.setattr(_Path, "write_text", boom)

        # MUST NOT raise. The function returns None on the silent-swallow path.
        result = sched_mod._write_heartbeat()
        assert result is None
        # Heartbeat was NOT created (write failed before content landed)
        assert not (tmp_path / ".hb").exists()


# ─────────────────────────────────────────────
# main shutdown handler
# ─────────────────────────────────────────────


class TestMainShutdownHandler:
    """Signal handler calls scheduler.shutdown(wait=False) without logging + sys.exit(0)."""

    def test_shutdown_handler_invokes_shutdown_and_exit(self, monkeypatch):
        """Capture the registered SIGTERM handler, invoke it, verify behavior.

        Behavior locked: shutdown(wait=False) called once (avoids deadlock when
        _self_restart triggers SIGTERM from a worker thread), logger.info is not
        called inside the signal handler (avoids re-entrant logging lock deadlock),
        and sys.exit(0) raises SystemExit(0).
        """
        from nuri import scheduler as sched_mod

        captured_handlers: dict = {}

        def fake_signal(signum, handler):
            captured_handlers[signum] = handler

        mock_scheduler = MagicMock()
        # Make scheduler.start() a no-op so main returns synchronously.
        mock_scheduler.start.return_value = None
        mock_logger = MagicMock()

        monkeypatch.setattr(sched_mod, "init_db", MagicMock())
        monkeypatch.setattr(sched_mod, "create_scheduler", MagicMock(return_value=mock_scheduler))
        monkeypatch.setattr(sched_mod.signal, "signal", fake_signal)
        monkeypatch.setattr(sched_mod, "logger", mock_logger)
        monkeypatch.setattr(sys, "argv", ["nuri.scheduler"])

        sched_mod.main()

        import signal as _signal

        assert _signal.SIGINT in captured_handlers
        assert _signal.SIGTERM in captured_handlers
        # The two handlers must be the same closure (same shutdown())
        assert captured_handlers[_signal.SIGINT] is captured_handlers[_signal.SIGTERM]

        # Reset logger mock so we only observe calls made inside the signal handler
        mock_logger.reset_mock()

        # Now invoke the captured handler — should call shutdown(wait=False) + sys.exit(0)
        handler = captured_handlers[_signal.SIGTERM]
        with pytest.raises(SystemExit) as exc_info:
            handler(_signal.SIGTERM, None)

        assert exc_info.value.code == 0
        mock_scheduler.shutdown.assert_called_once_with(wait=False)
        mock_logger.info.assert_not_called()


# ─────────────────────────────────────────────
# __main__ guard
# ─────────────────────────────────────────────


class TestMainGuard:
    """Line 558: `if __name__ == "__main__": main()`."""

    def test_module_run_invokes_main(self, monkeypatch):
        """Run scheduler as `__main__` via runpy, with main() patched.

        Note: per tests/CLAUDE.md, `runpy.run_module` re-executes the source so
        we must patch at the source level (`nuri.scheduler.main`) using a
        sys.modules pre-injection so the freshly-executed module sees our patch.
        """
        import runpy

        # Pre-import so we can monkeypatch, then runpy will reload — to avoid
        # re-execution invalidating our mock, we instead use a different
        # technique: patch sys.argv to --dry-run so main() exits cleanly,
        # then assert the scheduler module printed its schedule banner.
        monkeypatch.setattr(sys, "argv", ["nuri.scheduler", "--dry-run"])

        # Suppress stdout
        import io

        buf = io.StringIO()
        monkeypatch.setattr(sys, "stdout", buf)

        # run_module re-executes nuri.scheduler with __name__ == "__main__".
        # The --dry-run flag makes main() return after printing the schedule.
        runpy.run_module("nuri.scheduler", run_name="__main__")

        out = buf.getvalue()
        # Banner emitted by print_schedule (line 517) — confirms main() was invoked.
        assert "Nuri-Quant Scheduler" in out, "__main__ guard must invoke main() which prints the banner"


class TestHeldAddShadowSkipReasons:
    """#788/#519 — skip 건수만으로는 '후보 없음(정상)'과 '필터 고장'이 구분 안 된다."""

    def test_skip_reason_histogram_is_logged(self, caplog):
        """프로덕션에서 6주 연속 `0건 emit / 19건 skip` 이 성공으로 기록됐고 그동안
        calibration 표본은 0건이었다. 사유는 `result.skipped` 에 이미 있었고 버려졌다.
        """
        import logging

        from nuri.scheduler import _run_held_add_shadow

        def fake_emit(**kwargs):
            return SimpleNamespace(
                candidates=[],
                skipped={
                    "AAA@a": "no mode triggered",
                    "BBB@a": "no mode triggered",
                    "CCC@a": "earnings blackout ±7d",
                },
                shadow_mode=True,
                shadow_mode_until="2026-12-31",
            )

        with (
            patch("nuri.trading.recommend.buy_candidate_emitter._get_factor_scores", return_value={}),
            patch("nuri.trading.recommend.buy_candidate_emitter._get_rsi_snapshot", return_value={}),
            patch("nuri.trading.recommend.buy_candidate_emitter._get_price_signals", return_value={}),
            # canonical 레짐만 스텁한다 (#1137) — "BULL" 은 classifier 가 절대 내지 않는 값
            patch("nuri.trading.recommend.buy_candidate_emitter._get_regime", return_value=("bull_low_vol", 18.5)),
            patch("nuri.trading.recommend.held_add.emit_held_add_shadow", side_effect=fake_emit),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_held_add_shadow()

        text = caplog.text
        assert "skip 사유" in text
        assert "no mode triggered 2건" in text
        assert "earnings blackout ±7d 1건" in text
        assert "AAA" not in text  # 티커는 로그에 남기지 않는다 (dict 키는 집계 대상 아님)

    def test_broken_skipped_shape_does_not_kill_the_job(self, caplog):
        """진단 집계 실패가 job 을 죽이면 안 된다 (#894 관측 비게이트)."""
        import logging

        from nuri.scheduler import _run_held_add_shadow

        def fake_emit(**kwargs):
            return SimpleNamespace(
                candidates=[], skipped=["not-a-dict"], shadow_mode=True, shadow_mode_until="2026-12-31"
            )

        with (
            patch("nuri.trading.recommend.buy_candidate_emitter._get_factor_scores", return_value={}),
            patch("nuri.trading.recommend.buy_candidate_emitter._get_rsi_snapshot", return_value={}),
            patch("nuri.trading.recommend.buy_candidate_emitter._get_price_signals", return_value={}),
            # canonical 레짐만 스텁한다 (#1137) — "BULL" 은 classifier 가 절대 내지 않는 값
            patch("nuri.trading.recommend.buy_candidate_emitter._get_regime", return_value=("bull_low_vol", 18.5)),
            patch("nuri.trading.recommend.held_add.emit_held_add_shadow", side_effect=fake_emit),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_held_add_shadow()

        assert "0건 emit / 1건 skip" in caplog.text  # 본 작업 로그는 살아남는다
        assert "실행 실패" not in caplog.text


# ─────────────────────────────────────────────
# 주간·상시 job 래퍼 — 실패 흡수 + 결과 로그
# ─────────────────────────────────────────────


class TestRunMaintenanceAudit:
    """`_run_maintenance_audit` — 주간 스캔. 결과는 로그로 남고 실패는 다른 job 으로 번지지 않는다."""

    def test_scan_is_requested_and_its_output_logged(self, caplog):
        import logging

        from nuri.scheduler import _run_maintenance_audit

        auditor = MagicMock()
        auditor.return_value.run.return_value = SimpleNamespace(output={"staged": 2})
        with (
            patch("nuri.agents.actors.maintenance_auditor.MaintenanceAuditor", auditor),
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _run_maintenance_audit()

        auditor.return_value.run.assert_called_once_with({"action": "scan"})
        assert "[maintenance_audit] {'staged': 2}" in caplog.text

    def test_exception_swallowed(self, caplog):
        import logging

        from nuri.scheduler import _run_maintenance_audit

        with (
            patch(
                "nuri.agents.actors.maintenance_auditor.MaintenanceAuditor",
                side_effect=RuntimeError("audit boom"),
            ),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_maintenance_audit()  # must not raise

        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["[maintenance_audit] 실행 실패: audit boom"]


class TestRunOffboxHeartbeat:
    """`_run_offbox_heartbeat` — 침묵이 신호라 여기서는 보내기만 하고, 실패는 로그로만 남긴다."""

    def test_heartbeat_is_sent(self):
        from nuri.scheduler import _run_offbox_heartbeat

        with patch("nuri.alerts.offbox_heartbeat.send_heartbeat") as send:
            _run_offbox_heartbeat()

        send.assert_called_once_with()

    def test_failure_is_logged_not_raised(self, caplog):
        import logging

        from nuri.scheduler import _run_offbox_heartbeat

        with (
            patch("nuri.alerts.offbox_heartbeat.send_heartbeat", side_effect=OSError("network down")),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _run_offbox_heartbeat()  # must not raise

        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["[offbox_heartbeat] 실행 실패: network down"]


class TestPruneReports:
    """`_prune_reports` — 보존 규칙은 모듈 기본값(30일 · 소비 산출물 최신 보존)을 그대로 쓴다."""

    def test_prunes_with_the_module_defaults_and_logs_the_count(self, caplog, tmp_path):
        import logging

        from nuri.scheduler import _prune_reports

        removed = [tmp_path / "2026-01-01", tmp_path / "2026-01-02"]
        with (
            patch("nuri.analysis.report_prune.prune_report_dirs", return_value=removed) as prune,
            caplog.at_level(logging.INFO, logger="nuri.scheduler"),
        ):
            _prune_reports()

        prune.assert_called_once_with()
        assert "prune_reports: 2 directories removed" in caplog.text

    def test_exception_swallowed_and_logged(self, caplog):
        """`_prune_reports` 예외가 스케줄러로 전파되지 않고 ERROR 로그로 남는다."""
        import logging

        from nuri.scheduler import _prune_reports

        with (
            patch("nuri.analysis.report_prune.prune_report_dirs", side_effect=OSError("disk error")),
            caplog.at_level(logging.ERROR, logger="nuri.scheduler"),
        ):
            _prune_reports()  # must not raise

        assert any(
            r.levelno == logging.ERROR and "prune_reports failed" in r.getMessage() and r.exc_info
            for r in caplog.records
        )


class TestSchedulerHardening:
    """스케줄러 timezone / backup timeout·경로 앵커 / unknown dispatch 회귀 테스트."""

    def test_create_scheduler_uses_asia_seoul_timezone(self):
        """BlockingScheduler 와 기본 cron 트리거가 호스트 OS TZ 와 무관하게 Asia/Seoul 이다."""
        from nuri.scheduler import create_scheduler

        scheduler = create_scheduler()
        assert str(scheduler.timezone) == "Asia/Seoul"
        stock_job = scheduler.get_job("stock_us_night")
        assert stock_job is not None
        assert str(stock_job.trigger.timezone) == "Asia/Seoul"
        premarket_job = scheduler.get_job("premarket_brief")
        assert premarket_job is not None
        assert str(premarket_job.trigger.timezone) == "US/Eastern"

    def test_run_backup_uses_anchored_path_and_timeout(self):
        """`_run_backup` 은 repo root 기준 절대 경로와 timeout=300 으로 실행한다."""
        from pathlib import Path

        from nuri.scheduler import BACKUP_SCRIPT, _run_backup

        expected_script = str(Path(__file__).resolve().parents[1] / BACKUP_SCRIPT)
        with patch("subprocess.run") as mock_run:
            _run_backup()

        mock_run.assert_called_once_with(["bash", expected_script], check=True, timeout=300)

    def test_dispatch_collector_unknown_raises_and_logs_warning(self, caplog):
        """알 수 없는 collector 이름은 WARNING 로그 후 ValueError 를 발생시킨다."""
        import logging

        from nuri.scheduler import _dispatch_collector

        with caplog.at_level(logging.WARNING, logger="nuri.scheduler"):
            with pytest.raises(ValueError, match="Unknown collector job: nonexistent_job"):
                _dispatch_collector("nonexistent_job")

        assert any(
            r.levelno == logging.WARNING and "Unknown collector job: nonexistent_job" in r.getMessage()
            for r in caplog.records
        )
