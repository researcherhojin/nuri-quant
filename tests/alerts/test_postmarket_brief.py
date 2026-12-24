"""Lock-tests for `nuri/alerts/postmarket_brief.py` (Issue #596 Phase 1).

8 behavioral lock-tests:
- Holdings PnL 합 = synthetic price delta × qty (±0.01% precision)
- pension 계좌 출력 제외 lock
- US session DST-aware dispatch (EDT/EST 양 상태)
- Idempotency (UPSERT, 같은 path 재실행 시 마지막 markdown 유지)
- Discord publish privacy gate (ticker+PnL combo abort)
- US session sector ETF schema lock (XLK..XLC 11종)
- KR session fallback (KOSPI200 만 emit)
- 빈 DB graceful — write_brief raise 안 함, 빈 markdown 출력

Test isolation: tmp_path + init_db(path), monkeypatch DB_PATH.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import yaml

from nuri.core.db import get_db, init_db, upsert_macro, upsert_portfolio, upsert_prices


@pytest.fixture(autouse=True)
def _without_local_strata(monkeypatch, tmp_path):
    from nuri.llm import strata_client

    monkeypatch.setattr(strata_client, "launcher", lambda: tmp_path / "strata")


def test_retro_uses_strata_when_ollama_is_unconfigured(monkeypatch):
    from nuri.alerts import postmarket_brief
    from nuri.llm import report

    monkeypatch.setenv("OLLAMA_HOST", "")
    monkeypatch.setattr(report, "_use_strata", lambda: True)
    with patch.object(report, "_generate_strata", return_value="변동성 기준을 확인한다") as generate:
        result = postmarket_brief._synthesize_retro_llm({"vix": 16}, [({"date": "2026-01-05", "vix": 16}, 1.2)])
    assert result == ["💡 변동성 기준을 확인한다"]
    generate.assert_called_once()


@pytest.fixture
def seeded_db(tmp_path, monkeypatch):
    """4 holdings × 5d price seed — synthetic PnL 계산 검증용.

    AAPL/NVDA: US, 005930.KS/035720.KS: KR. 각 close 직선 trend 로 (close - prev_close)
    예측 가능. macro 도 VIX/F&G/USD-KRW 시드.
    """
    import nuri.core.db as db_mod

    path = tmp_path / "post.db"
    init_db(path)
    monkeypatch.setattr(db_mod, "DB_PATH", path)

    upsert_portfolio(
        [
            {
                "account": "Main",
                "ticker": "AAPL",
                "quantity": 10,
                "avg_price": 180,
                "currency": "USD",
                "sector": "Tech",
            },
            {"account": "Main", "ticker": "NVDA", "quantity": 5, "avg_price": 130, "currency": "USD", "sector": "Semi"},
            {
                "account": "KR_acct",
                "ticker": "005930.KS",
                "quantity": 4,
                "avg_price": 60000,
                "currency": "KRW",
                "sector": "Semi",
            },
            {
                "account": "Pension_acct",
                "ticker": "VOO",
                "quantity": 2,
                "avg_price": 500,
                "currency": "USD",
                "sector": "ETF",
            },
        ],
        path,
    )

    # 5d price series — 매일 +1 (US) / +100 (KR) 단순 trend
    dates = pd.date_range("2026-04-27", periods=5, freq="B")
    rows = []
    for t, base, step in (
        ("AAPL", 200.0, 1.0),
        ("NVDA", 150.0, 1.0),
        ("005930.KS", 70000.0, 100.0),
        ("VOO", 520.0, 1.0),
        ("SPY", 550.0, 0.5),
        ("069500.KS", 38000.0, 50.0),
    ):
        for i, d in enumerate(dates):
            close = base + i * step
            rows.append(
                {
                    "ticker": t,
                    "date": d.strftime("%Y-%m-%d"),
                    "open": close - 0.5,
                    "high": close + 1,
                    "low": close - 1,
                    "close": close,
                    "volume": 1000000,
                    "adj_close": close,
                }
            )
    upsert_prices(pd.DataFrame(rows), path)

    # Macro: VIX/F&G/USD-KRW 2-point latest+prev
    upsert_macro(
        [
            {"indicator": "vix", "date": "2026-04-30", "value": 18.0, "source": "test"},
            {"indicator": "vix", "date": "2026-05-01", "value": 16.5, "source": "test"},
            {"indicator": "fear_greed", "date": "2026-04-30", "value": 55, "source": "test"},
            {"indicator": "fear_greed", "date": "2026-05-01", "value": 60, "source": "test"},
            {"indicator": "usd_krw", "date": "2026-04-30", "value": 1380, "source": "test"},
            {"indicator": "usd_krw", "date": "2026-05-01", "value": 1390, "source": "test"},
        ],
        path,
    )
    return path


@pytest.fixture
def portfolio_yaml(tmp_path, monkeypatch):
    """Synthetic portfolio.yaml — Main=core, KR_acct=long_term, Pension_acct=pension."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    yaml_path = config_dir / "portfolio.yaml"
    yaml_path.write_text(
        yaml.dump(
            {
                "accounts": {
                    "Main": {"strategy": "core"},
                    "KR_acct": {"strategy": "long_term"},
                    "Pension_acct": {"strategy": "pension"},
                }
            }
        )
    )
    # postmarket_brief._resolve_strategy_name 은 parents[2]/config/portfolio.yaml 을 읽음
    # → 모듈 __file__ 을 tmp_path 하위로 redirect
    import nuri.alerts.postmarket_brief as pmb

    monkeypatch.setattr(pmb, "__file__", str(tmp_path / "nuri" / "alerts" / "postmarket_brief.py"))
    return yaml_path


def test_filter_session_holdings_includes_kosdaq_only_in_kr():
    from nuri.alerts.postmarket_brief import _filter_session_holdings

    rows = [{"ticker": ticker} for ticker in ("000001.KS", " 000002.kq ", "AAPL")]
    holdings = {"demo": {"strategy": "core", "rows": rows}}

    kr = _filter_session_holdings(holdings, "kr")
    us = _filter_session_holdings(holdings, "us")

    assert kr == {"demo": {"strategy": "core", "rows": rows[:2]}}
    assert us == {"demo": {"strategy": "core", "rows": rows[2:]}}


def test_holdings_pnl_sum_matches_synthetic_delta(seeded_db, portfolio_yaml):
    """4 holdings × 5d 시드 → 마지막 일 PnL 합 = step × qty (±0.01%)."""
    from nuri.alerts.postmarket_brief import (
        _compute_holdings_pnl,
        _filter_actionable_accounts,
        _filter_session_holdings,
        _load_holdings_with_strategy,
    )

    holdings = _load_holdings_with_strategy()
    # US session 기준 — Main 계좌 AAPL/NVDA 만 (Pension_acct/VOO 는 actionable filter 에서 제외)
    us_only = _filter_session_holdings(holdings, "us")
    actionable = _filter_actionable_accounts(us_only)
    pnl = _compute_holdings_pnl(actionable)
    # AAPL: step 1 × 10 qty = 10. NVDA: step 1 × 5 qty = 5. total_abs = 15.
    assert abs(pnl["total_abs"] - 15.0) < 0.01, f"PnL mismatch: {pnl['total_abs']}"


def test_pension_excluded_from_postmarket(seeded_db, portfolio_yaml, tmp_path):
    """`account.strategy == "pension"` holdings 가 markdown 출력에 미포함."""
    from nuri.alerts.postmarket_brief import write_brief

    # Discord publish skip — outbox stub
    # `_publish_discord` 는 함수 내부에서 from nuri.agents.discord.outbox import
    # _privacy_gate_payload, stage_brief 를 호출 — outbox 자체를 차단해 실제 DB
    # 없이 lock-test 진행 (fn under test 자체가 아닌 dependency 만 mock).
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        path = write_brief("us", date="2026-05-01")
    md = path.read_text()
    # Pension 계좌의 VOO 는 출력에 포함 안 됨
    assert "VOO" not in md, f"Pension VOO leaked into postmarket brief:\n{md}"
    # Main 계좌 AAPL/NVDA 는 포함
    assert "AAPL" in md
    assert "NVDA" in md


def test_write_brief_stages_stop_breach(seeded_db, portfolio_yaml):
    """Tier 1a wiring lock — write_brief 가 손절 이탈 종목을 SELL 로 stage.

    배선을 되돌리면(write_brief 의 stage_stop_breach_briefs 호출 제거) FAIL.
    """
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    spy = MagicMock(return_value=1)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.risk_signals.stage_stop_breach_briefs", spy),
    ):
        write_brief("us", date="2026-05-01")

    # write_brief 가 세션/날짜/db_path 를 그대로 전달해 호출
    spy.assert_called_once()
    args, kwargs = spy.call_args
    assert args[0] == "us"  # session
    assert args[1] == "2026-05-01"  # date


def test_write_brief_stages_portfolio_drift_us_only(seeded_db, portfolio_yaml):
    """Tier 1b/1c wiring lock — write_brief('us') 만 집중도+섹터 REBALANCE 를 stage.

    배선 제거 시 FAIL. US-only 게이트(P2-2): kr/us 양 세션 호출 시 dispatcher 가
    US 행 sent 처리 후 KR 재삽입해 하루 2건 나던 것을 단일 세션으로 차단.
    """
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    conc_spy = MagicMock(return_value=0)
    sect_spy = MagicMock(return_value=0)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", conc_spy),
        patch("nuri.alerts.portfolio_signals.stage_sector_briefs", sect_spy),
    ):
        write_brief("us", date="2026-05-01")
        write_brief("kr", date="2026-05-01")

    conc_spy.assert_called_once()  # US 만 — KR 은 호출 안 함
    sect_spy.assert_called_once()
    assert conc_spy.call_args[0][0] == "2026-05-01"  # date 전달
    assert sect_spy.call_args[0][0] == "2026-05-01"


def test_write_brief_stages_stale_input_cards(seeded_db, portfolio_yaml):
    """Tier 1e 배선 (#1090) — 낡은 입력 카드가 브리프에서 stage 되는가.

    배선을 지우면 FAIL. 이게 없던 동안 포트폴리오가 15일 낡은 채로 지나갔고, 카드
    스트림에는 한 줄도 안 떴다 (freshness 는 임베드 색으로만 표현됐다).
    """
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    stale_spy = MagicMock(return_value=0)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_stale_input_briefs", stale_spy),
    ):
        write_brief("us", date="2026-05-01")
        write_brief("kr", date="2026-05-01")

    stale_spy.assert_called_once()  # US 만
    assert stale_spy.call_args[0][0] == "2026-05-01"


def test_write_brief_survives_stale_input_staging_error(seeded_db, portfolio_yaml):
    """Tier 1e staging 이 raise 해도 (1) write_brief 는 정상 반환 + (2) 뒤따르는
    집중도 stage 는 여전히 시도된다.

    관측(입력 신선도)이 본 작업(브리프 생성)을 죽이면 안 된다 — #894 와 같은 형태다.
    per-concern best-effort 패턴을 Tier 1e 에도 적용했는지 잠근다.
    """
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    conc_spy = MagicMock(return_value=0)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_stale_input_briefs", side_effect=RuntimeError("boom")),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", conc_spy),
    ):
        path = write_brief("us", date="2026-05-01")

    assert path is not None, "관측 실패가 브리프 생성을 죽였다"
    conc_spy.assert_called_once()  # 앞 tier 실패가 뒤 tier 를 막지 않는다.


def test_write_brief_survives_portfolio_drift_staging_error(seeded_db, portfolio_yaml):
    """집중도 staging 이 raise 해도 (1) write_brief 는 정상 반환 + (2) 섹터는 여전히
    시도됨 (독립 best-effort — 한쪽 실패가 다른 쪽을 막지 않음)."""
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    sect_spy = MagicMock(return_value=0)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", side_effect=RuntimeError("boom")),
        patch("nuri.alerts.portfolio_signals.stage_sector_briefs", sect_spy),
    ):
        path = write_brief("us", date="2026-05-01")  # 예외 전파 안 함

    assert path.exists()  # 브리프 자체는 생성됨
    sect_spy.assert_called_once()  # 집중도 실패해도 섹터는 시도됨


def test_write_brief_survives_sector_staging_error(seeded_db, portfolio_yaml):
    """섹터 staging 이 raise 해도 write_brief 는 정상 반환 (섹터 독립 except)."""
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", MagicMock(return_value=0)),
        patch("nuri.alerts.portfolio_signals.stage_sector_briefs", side_effect=RuntimeError("boom")),
    ):
        path = write_brief("us", date="2026-05-01")  # 예외 전파 안 함

    assert path.exists()


def test_write_brief_stages_sleeve_breach_us_only(seeded_db, portfolio_yaml):
    """Tier 1d wiring lock — §3.11 슬리브 초과도 US 세션에서만 stage (#834).

    배선 제거 시 FAIL. `nuri/analysis/sleeve.py` 가 존재해도 여기 호출이 없으면
    사용자는 상한 초과를 영영 못 본다 — 오늘 하루 반복해서 나온 "wired ≠ live" 패턴.
    """
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    sleeve_spy = MagicMock(return_value=0)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", MagicMock(return_value=0)),
        patch("nuri.alerts.portfolio_signals.stage_sector_briefs", MagicMock(return_value=0)),
        patch("nuri.alerts.portfolio_signals.stage_sleeve_briefs", sleeve_spy),
    ):
        write_brief("us", date="2026-05-01")
        write_brief("kr", date="2026-05-01")

    sleeve_spy.assert_called_once()
    assert sleeve_spy.call_args[0][0] == "2026-05-01"


def test_write_brief_survives_sleeve_staging_error(seeded_db, portfolio_yaml):
    """슬리브 staging 이 raise 해도 write_brief 는 정상 반환 (독립 best-effort)."""
    from unittest.mock import MagicMock

    from nuri.alerts.postmarket_brief import write_brief

    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        patch("nuri.alerts.portfolio_signals.stage_concentration_briefs", MagicMock(return_value=0)),
        patch("nuri.alerts.portfolio_signals.stage_sector_briefs", MagicMock(return_value=0)),
        patch("nuri.alerts.portfolio_signals.stage_sleeve_briefs", side_effect=RuntimeError("boom")),
    ):
        path = write_brief("us", date="2026-05-01")  # 예외 전파 안 함

    assert path.exists()


def test_us_session_dst_aware_cron_dispatch():
    """NYSE 16:30 ET window 함수 자체 — EDT (KST 05:30) / EST (KST 06:30).

    ⚠️ 이 테스트는 window **함수만** 본다. 실제 cron 이 그 시각에 등록돼 있는지는
    `test_registered_us_crons_actually_hit_the_window_in_both_dst_regimes` 가 본다 —
    둘을 나눠두지 않아 EDT 8개월 공백을 이 파일이 통과시켰다.
    """
    from nuri.alerts.postmarket_brief import _is_now_within_us_postclose_window

    # EST (Jan 15, 2026, 06:30 KST) → NYSE 16:30 ET (DST off) → window 진입
    est_kst = datetime(2026, 1, 15, 6, 30, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    assert _is_now_within_us_postclose_window(_now_kst=est_kst) is True

    # EDT (Jul 15, 2026, 06:30 KST) → NYSE 17:30 ET (DST on, 60min late) → skip
    edt_kst = datetime(2026, 7, 15, 6, 30, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    assert _is_now_within_us_postclose_window(_now_kst=edt_kst) is False

    # EDT (Jul 15, 2026, 05:30 KST) → NYSE 16:30 ET → window 진입
    edt_kst_correct = datetime(2026, 7, 15, 5, 30, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    assert _is_now_within_us_postclose_window(_now_kst=edt_kst_correct) is True


def test_idempotency_re_run_same_date_upserts(seeded_db, portfolio_yaml):
    """같은 (date, session) 재실행 시 markdown 파일 덮어쓰기 (UPSERT 의미)."""
    from nuri.alerts.postmarket_brief import write_brief

    # `_publish_discord` 는 함수 내부에서 from nuri.agents.discord.outbox import
    # _privacy_gate_payload, stage_brief 를 호출 — outbox 자체를 차단해 실제 DB
    # 없이 lock-test 진행 (fn under test 자체가 아닌 dependency 만 mock).
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        path1 = write_brief("kr", date="2026-05-01")
        first_content = path1.read_text()
        path2 = write_brief("kr", date="2026-05-01")
        second_content = path2.read_text()
    assert path1 == path2, "Same (date, session) must yield identical path"
    # Generated timestamp 가 다를 수 있으므로 markdown 헤더만 비교 — 둘 다 valid
    assert "Post-market Brief" in first_content
    assert "Post-market Brief" in second_content


def test_discord_publish_privacy_gate_blocks_holdings_combo():
    """`_publish_discord` 가 payload privacy violation 발견 시 publish abort + None.

    여기선 ticker+PnL combo 가 누설되는 가짜 payload 를 만들어 gate 가 차단함을 lock.
    """
    from nuri.alerts.postmarket_brief import _publish_discord

    # Fake violation finding mimicking scripts/verify/check_privacy_leak.Finding shape
    # (category / pattern attrs only — privacy gate caller 는 list 길이로 결정)
    fake_finding = type("F", (), {"category": "ticker_pnl", "pattern": "AAPL +5%"})()
    # `_publish_discord` 가 함수 내부에서 from nuri.agents.discord.outbox import
    # _privacy_gate_payload, stage_brief 하므로 source module 에 패치.
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[fake_finding]),
        patch("nuri.agents.discord.outbox.stage_brief") as stage_mock,
    ):
        result = _publish_discord({"session": "us", "date": "2026-05-01", "kind": "INFO"})
    assert result is None, "Privacy violation must abort publish"
    stage_mock.assert_not_called()  # stage_brief 호출 자체가 안 일어남


def test_sector_movers_us_returns_11_spdrs(seeded_db):
    """US session sector ETF schema — 11 SPDR (XLK/XLF/XLE/XLV/XLP/XLY/XLB/XLI/XLU/XLRE/XLC)."""
    from nuri.alerts.postmarket_brief import US_SECTOR_ETFS, _load_sector_movers

    sectors = _load_sector_movers("us")
    expected = {"XLK", "XLF", "XLE", "XLV", "XLP", "XLY", "XLB", "XLI", "XLU", "XLRE", "XLC"}
    actual = {s["ticker"] for s in sectors}
    assert actual == expected, f"Expected 11 SPDR sectors, got {actual}"
    assert set(US_SECTOR_ETFS) == expected
    assert len(sectors) == 11


def test_sector_movers_kr_fallback_kospi200(seeded_db):
    """KR session sector ETF 부재 시 fallback — KOSPI200 (069500.KS) 만 emit."""
    from nuri.alerts.postmarket_brief import _load_sector_movers

    sectors = _load_sector_movers("kr")
    tickers = [s["ticker"] for s in sectors]
    assert "069500.KS" in tickers, f"KR fallback must include KOSPI200 ETF: {tickers}"
    # KR sector ETF universe 는 fallback only (KOSPI200) — schema lock
    assert tickers == ["069500.KS"]


def test_empty_db_graceful_degradation(tmp_path, monkeypatch):
    """빈 DB 에서 `write_brief` 가 raise 안 함 + "데이터 없음" markdown 출력."""
    import nuri.alerts.postmarket_brief as pmb
    import nuri.core.db as db_mod

    path = tmp_path / "empty.db"
    init_db(path)
    monkeypatch.setattr(db_mod, "DB_PATH", path)
    # portfolio.yaml 도 없는 상태 — _resolve_strategy_name 이 'core' fallback
    monkeypatch.setattr(pmb, "__file__", str(tmp_path / "nuri" / "alerts" / "postmarket_brief.py"))

    # `_publish_discord` 는 함수 내부에서 from nuri.agents.discord.outbox import
    # _privacy_gate_payload, stage_brief 를 호출 — outbox 자체를 차단해 실제 DB
    # 없이 lock-test 진행 (fn under test 자체가 아닌 dependency 만 mock).
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        out_path = pmb.write_brief("us", date="2026-05-01")
    md = out_path.read_text()
    assert "Post-market Brief" in md
    assert "데이터 없음" in md, f"Empty DB must surface '데이터 없음':\n{md}"


# ─── Scheduler registration lock ──────────────────────────────────────────
def test_postmarket_jobs_registered_in_scheduler():
    """SCHEDULES 에 `postmarket_brief_kr` + `postmarket_brief_us_a/b` 등록."""
    from nuri.scheduler import SCHEDULES

    names = [j["name"] for j in SCHEDULES]
    assert "postmarket_brief_kr" in names
    assert "postmarket_brief_us_a" in names
    assert "postmarket_brief_us_b" in names

    kr = next(j for j in SCHEDULES if j["name"] == "postmarket_brief_kr")
    assert kr["cron"] == "0 16 * * 1-5", "KR session must fire at KST 16:00 weekdays"


def test_registered_us_crons_actually_hit_the_window_in_both_dst_regimes():
    """등록된 cron 중 최소 하나가 각 DST 시기의 window 에 들어가야 한다.

    회귀 잠금 — 이전 등록(06:30·07:30 KST)은 **EDT 8개월간 어느 것도 window 에
    못 들어갔다**(06:30→NYSE 17:30 ET, 07:30→18:30 ET). 그래서 US 브리프가 한 번도
    생성되지 않았고, 프로덕션 `data/reports/postmarket/` 에 `*-us.md` 는 0개인 채
    `*-kr.md` 만 50개 쌓였다. 손절 SELL 과 Tier 1b/1c/1d REBALANCE 가 동시에 침묵했다.

    기존 `test_us_session_dst_aware_cron_dispatch` 는 window **함수만** 검증해
    이 결함을 못 봤다 — 함수는 05:30 을 옳게 True 로 답했고, 아무도 05:30 에
    cron 이 없다는 걸 묻지 않았다. 여기서는 SCHEDULES 의 실제 등록 시각을 읽는다.
    """
    from nuri.alerts.postmarket_brief import _is_now_within_us_postclose_window
    from nuri.scheduler import SCHEDULES

    us_crons = [j["cron"] for j in SCHEDULES if j["name"].startswith("postmarket_brief_us")]
    assert us_crons, "US postmarket job 이 등록돼 있어야 한다"

    for label, day in (("EDT", "2026-07-15"), ("EST", "2026-01-15")):
        hits = []
        for cron in us_crons:
            minute, hour = cron.split()[0], cron.split()[1]
            now = datetime.fromisoformat(f"{day}T{int(hour):02d}:{int(minute):02d}:00").replace(
                tzinfo=ZoneInfo("Asia/Seoul")
            )
            if _is_now_within_us_postclose_window(_now_kst=now):
                hits.append(cron)
        assert hits, f"{label} 기간에 window 에 드는 cron 이 없다 — US 브리프가 그 기간 내내 안 돈다 (등록: {us_crons})"


# ─────────────────────────────────────────────────────────────────────────────
# 미커버 branch 일괄 lock-tests — Codecov patch 87% → 100% 목표 (#605 review)
# ─────────────────────────────────────────────────────────────────────────────


def test_resolve_strategy_name_missing_yaml_returns_default(monkeypatch, tmp_path):
    """portfolio.yaml load 실패 시 default 'core' return (line 68-69)."""
    from nuri.alerts import postmarket_brief as pm

    nonexistent = tmp_path / "no" / "portfolio.yaml"
    monkeypatch.setattr(pm, "Path", lambda *a, **kw: nonexistent)
    # _resolve_strategy_name 의 try/except 가 default 'core' 반환
    name = pm._resolve_strategy_name("any_account")
    assert name == "core"


def test_compute_holdings_pnl_handles_none_close_or_qty(seeded_db):
    """close/prev/qty 가 None/0 인 row 는 pnl_abs=None 으로 surface (line 154-159)."""
    from nuri.alerts.postmarket_brief import _compute_holdings_pnl

    holdings = {
        "acct_a": {
            "strategy": "core",
            "rows": [
                {"ticker": "AAA", "qty": 0, "close": 100, "prev_close": 95, "avg_price": 90},
                {"ticker": "BBB", "qty": 5, "close": None, "prev_close": 95, "avg_price": 90},
                {"ticker": "CCC", "qty": 5, "close": 100, "prev_close": None, "avg_price": 90},
            ],
        }
    }
    result = _compute_holdings_pnl(holdings)
    assert len(result["rows"]) == 3
    for r in result["rows"]:
        assert r["pnl_abs"] is None, f"{r['ticker']} pnl_abs should be None"
        assert r["pnl_pct"] is None
    assert result["total_abs"] == 0.0
    assert result["total_pct_weighted"] == 0.0


def test_load_sector_movers_query_exception_returns_none(monkeypatch, seeded_db):
    """prices query 실패 시 sector mover entry 는 close=None / delta_pct=None (line 191-193)."""
    from nuri.alerts import postmarket_brief as pm

    def boom(*args, **kwargs):
        raise RuntimeError("query exploded")

    monkeypatch.setattr(pm, "query", boom)
    rows = pm._load_sector_movers("us", db_path=seeded_db)
    # 11 SPDR ETFs all with None close/delta_pct
    assert len(rows) == 11
    for r in rows:
        assert r["close"] is None
        assert r["delta_pct"] is None


def test_format_markdown_skips_missing_macro(seeded_db):
    """macro dict 의 None entry 는 skip (line 228 continue branch)."""
    from nuri.alerts.postmarket_brief import _format_markdown

    macro = {"vix": None, "fear_greed": None}  # all None → skip every iteration
    md = _format_markdown(
        "us",
        "2026-05-04",
        macro=macro,
        holdings={},
        pnl={"total_abs": 0, "total_pct_weighted": 0, "rows": []},
        sectors=[],
    )
    # Macro Snapshot section 존재하지만 indicator line 없음
    assert "## Macro Snapshot" in md
    # 모든 indicator None → 어떤 macro line 도 emit 안 됨
    assert "VIX:" not in md and "F&G:" not in md


def test_publish_discord_gate_exception_aborts(monkeypatch):
    """privacy gate 자체가 raise 하면 publish abort + None return (line 323-325)."""
    from nuri.alerts.postmarket_brief import _publish_discord

    def gate_raises(payload):
        raise RuntimeError("gate fault")

    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", side_effect=gate_raises),
        patch("nuri.agents.discord.outbox.stage_brief") as stage_mock,
    ):
        result = _publish_discord({"session": "us", "date": "2026-05-04"})
    assert result is None
    stage_mock.assert_not_called()


def test_is_within_us_postclose_window_inside(monkeypatch):
    """KST 06:30 (= NYSE 16:30 ET, EST 기간) 시 window 내 → True (line 392-395)."""
    import datetime
    from zoneinfo import ZoneInfo

    from nuri.alerts.postmarket_brief import _is_now_within_us_postclose_window

    # EST 기간 KST 06:30 — NYSE 16:30 정확히
    est_winter_kst = datetime.datetime(2026, 12, 15, 6, 30, tzinfo=ZoneInfo("Asia/Seoul"))
    assert _is_now_within_us_postclose_window(_now_kst=est_winter_kst) is True


def test_is_within_us_postclose_window_outside():
    """KST 12:00 정오 — NYSE 22:00 ET 야간, window 밖 → False."""
    import datetime
    from zoneinfo import ZoneInfo

    from nuri.alerts.postmarket_brief import _is_now_within_us_postclose_window

    noon_kst = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    assert _is_now_within_us_postclose_window(_now_kst=noon_kst) is False


def test_run_postmarket_us_dst_aware_skips_outside_window(monkeypatch):
    """window 밖이면 write_brief 호출 없이 None return (line 399-401)."""
    from nuri.alerts import postmarket_brief as pm

    monkeypatch.setattr(pm, "_is_now_within_us_postclose_window", lambda: False)
    called: list[bool] = []
    monkeypatch.setattr(pm, "write_brief", lambda *a, **kw: called.append(True))
    rc = pm.run_postmarket_us_dst_aware()
    assert rc is None
    assert called == []


def test_run_postmarket_us_dst_aware_proceeds_in_window(monkeypatch, tmp_path):
    """window 내이면 write_brief('us') 호출 + 그 결과 path 반환 (line 402-406)."""
    from nuri.alerts import postmarket_brief as pm

    monkeypatch.setattr(pm, "_is_now_within_us_postclose_window", lambda: True)
    sentinel_path = tmp_path / "sentinel.md"
    monkeypatch.setattr(pm, "write_brief", lambda session, date=None, db_path=None: sentinel_path)
    rc = pm.run_postmarket_us_dst_aware()
    assert rc == sentinel_path


def test_main_cli_writes_brief(monkeypatch, capsys, tmp_path):
    """main(['--session', 'kr']) 가 write_brief 호출 + path 출력 (line 410)."""
    from nuri.alerts import postmarket_brief as pm

    sentinel = tmp_path / "out.md"
    monkeypatch.setattr(pm, "write_brief", lambda session, date=None, db_path=None: sentinel)
    rc = pm.main(["--session", "kr"])
    assert rc == 0
    assert str(sentinel) in capsys.readouterr().out


def test_brief_common_macro_query_exception_skipped(monkeypatch, seeded_db):
    """macro indicator query 실패 시 해당 entry None 으로 skip (line 44-45)."""
    from nuri.alerts import _brief_common as bc

    def boom(*a, **kw):
        raise RuntimeError("macro fault")

    monkeypatch.setattr(bc, "query", boom)
    snapshot = bc.load_macro_snapshot(db_path=seeded_db)
    # query 가 모든 indicator 에서 raise → 모든 키 None 유지
    assert snapshot["vix"] is None
    assert snapshot["spy"] is None


def test_format_holdings_table_empty_returns_placeholder():
    """빈 list → '보유 없음' placeholder (line 73)."""
    from nuri.alerts._brief_common import format_holdings_table

    assert format_holdings_table([]) == "_보유 없음_"


def test_format_markdown_macro_without_delta(seeded_db):
    """macro entry 에 delta 없음 (d is None) → 'date' 만 표시 (line 228)."""
    from nuri.alerts.postmarket_brief import _format_markdown

    macro = {"vix": {"value": 17.0, "date": "2026-05-04"}}  # delta key 없음
    md = _format_markdown(
        "us",
        "2026-05-04",
        macro=macro,
        holdings={},
        pnl={"total_abs": 0, "total_pct_weighted": 0, "rows": []},
        sectors=[],
    )
    assert "VIX: 17.00 (2026-05-04)" in md


def test_scheduler_runner_kr_swallows_exception(monkeypatch, caplog):
    """_run_postmarket_brief_kr 가 write_brief raise 시 logger.error + 진행 (graceful)."""
    import logging

    from nuri import scheduler

    def boom(*a, **kw):
        raise RuntimeError("write_brief explode")

    monkeypatch.setattr("nuri.alerts.postmarket_brief.write_brief", boom)
    with caplog.at_level(logging.ERROR, logger="nuri.scheduler"):
        scheduler._run_postmarket_brief_kr()
    assert any("postmarket_brief_kr" in r.message and "실행 실패" in r.message for r in caplog.records)


def test_scheduler_runner_kr_calls_write_brief(monkeypatch):
    """_run_postmarket_brief_kr 정상 path: write_brief('kr') 1회 호출."""
    from nuri import scheduler

    called: list[str] = []
    monkeypatch.setattr("nuri.alerts.postmarket_brief.write_brief", lambda s, *a, **kw: called.append(s))
    scheduler._run_postmarket_brief_kr()
    assert called == ["kr"]


def test_scheduler_runner_us_swallows_exception(monkeypatch, caplog):
    """_run_postmarket_brief_us 가 raise 시 logger.error 후 swallow."""
    import logging

    from nuri import scheduler

    def boom(*a, **kw):
        raise RuntimeError("dst aware explode")

    monkeypatch.setattr("nuri.alerts.postmarket_brief.run_postmarket_us_dst_aware", boom)
    with caplog.at_level(logging.ERROR, logger="nuri.scheduler"):
        scheduler._run_postmarket_brief_us()
    assert any("postmarket_brief_us" in r.message and "실행 실패" in r.message for r in caplog.records)


def test_scheduler_runner_us_calls_dst_aware(monkeypatch):
    """_run_postmarket_brief_us 정상 path: run_postmarket_us_dst_aware 호출."""
    from nuri import scheduler

    called: list[bool] = []
    monkeypatch.setattr("nuri.alerts.postmarket_brief.run_postmarket_us_dst_aware", lambda: called.append(True))
    scheduler._run_postmarket_brief_us()
    assert called == [True]


# ─── Phase 2 (#596): market_postmortem persistence ──────────────────────────


def test_write_brief_persists_postmortem_row(seeded_db, portfolio_yaml):
    """Phase 2: write_brief() 1회 실행 → market_postmortem row 1개 누적."""
    from nuri.alerts.postmarket_brief import write_brief
    from nuri.core.db import query

    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        write_brief("us", date="2026-05-01")

    rows = query(
        "SELECT * FROM market_postmortem WHERE date = ? AND session = ?",
        ("2026-05-01", "us"),
        db_path=seeded_db,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["vix"] == 16.5
    assert row["fear_greed"] == 60.0
    # 5d delta is None (only 2 macro rows seeded — < 6 required)
    assert row["vix_5d_delta"] is None
    # holdings_total_pnl_pct populated from compute step
    assert row["holdings_total_pnl_pct"] is not None


def test_write_brief_postmortem_idempotent(seeded_db, portfolio_yaml):
    """같은 (date, session) 두 번 호출 → row 1개 유지 (PK UPSERT)."""
    from nuri.alerts.postmarket_brief import write_brief
    from nuri.core.db import query

    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        write_brief("us", date="2026-05-01")
        write_brief("us", date="2026-05-01")

    rows = query(
        "SELECT COUNT(*) AS n FROM market_postmortem",
        db_path=seeded_db,
    )
    assert rows[0]["n"] == 1


def test_write_brief_postmortem_failure_does_not_break_brief(seeded_db, portfolio_yaml, monkeypatch):
    """upsert_postmortem 가 raise 해도 브리프 markdown 자체는 생성 (graceful)."""
    import nuri.alerts.postmarket_brief as pmb
    from nuri.alerts.postmarket_brief import write_brief

    def _boom(*a, **kw):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(pmb, "_persist_postmortem", _boom)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        path = write_brief("us", date="2026-05-01")
    assert path.exists()  # markdown still written


def test_write_brief_survives_stop_breach_staging_failure(seeded_db, portfolio_yaml, monkeypatch):
    """손절 신호 staging 이 죽어도 브리프 자체는 나가야 한다.

    Tier 1a 는 브리프에 얹는 **부가** 신호다. 여기서 예외가 새면 손절 신호 하나
    때문에 그날 브리프가 통째로 사라진다 — 신호를 잃는 것과 브리프를 잃는 것은
    피해 규모가 다르다.

    Gotcha-Test Pair: 이 try/except 를 지우면 예외가 새어 FAIL.
    """
    import nuri.alerts.risk_signals as rs
    from nuri.alerts.postmarket_brief import write_brief

    def _boom(*a, **kw):
        raise RuntimeError("simulated staging failure")

    monkeypatch.setattr(rs, "stage_stop_breach_briefs", _boom)
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
    ):
        path = write_brief("us", date="2026-05-01")
    assert path.exists(), "부가 신호 실패가 브리프를 통째로 죽였다"


@pytest.mark.parametrize("failing", ["stage_trailing_briefs", "stage_take_profit_briefs"])
def test_write_brief_survives_a_profit_signal_staging_failure(seeded_db, portfolio_yaml, monkeypatch, caplog, failing):
    """트레일링·익절 staging 은 각자 별도 try 다 — 한쪽이 죽어도 브리프와 다른 쪽 신호는 나간다.

    둘을 한 try 로 합치면 트레일링 실패가 익절 신호까지 삼킨다(1b/1c/1d 와 같은 per-concern 원칙).
    """
    import logging

    import nuri.alerts.profit_signals as ps
    from nuri.alerts.postmarket_brief import write_brief

    called = []

    def stub_for(name):
        def stage(session, d, db_path=None):
            called.append(name)
            if name == failing:
                raise RuntimeError("simulated staging failure")

        return stage

    for name in ("stage_trailing_briefs", "stage_take_profit_briefs"):
        monkeypatch.setattr(ps, name, stub_for(name))
    with (
        patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
        patch("nuri.agents.discord.outbox.stage_brief", return_value=None),
        caplog.at_level(logging.WARNING, logger="nuri.alerts.postmarket_brief"),
    ):
        path = write_brief("us", date="2026-05-01")

    assert path.exists(), "부가 신호 실패가 브리프를 통째로 죽였다"
    assert called == ["stage_trailing_briefs", "stage_take_profit_briefs"]
    expected = {
        "stage_trailing_briefs": "trailing give-back brief staging 실패",
        "stage_take_profit_briefs": "take-profit brief staging 실패",
    }[failing]
    assert expected in caplog.text


# ─── _load_5d helpers — empty / coerce-error / zero-divisor branches ─────


class TestLoad5dHelpers:
    """`_load_5d_macro_delta` (lines 362-369) + `_load_5d_price_delta_pct` (379-385)."""

    def test_macro_delta_returns_none_when_under_6_rows(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_macro_delta

        path = tmp_path / "macro.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        # 3 rows only
        records = [
            {"date": "2026-04-25", "indicator": "VIX", "value": 18.0, "source": "test"},
            {"date": "2026-04-26", "indicator": "VIX", "value": 19.0, "source": "test"},
            {"date": "2026-04-27", "indicator": "VIX", "value": 20.0, "source": "test"},
        ]
        upsert_macro(records, path)

        assert _load_5d_macro_delta("VIX", db_path=path) is None

    def test_macro_delta_handles_non_numeric_value(self, tmp_path, monkeypatch):
        """value 컬럼이 non-numeric → TypeError/ValueError fallback (lines 367-368)."""
        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_macro_delta
        from nuri.core.db import get_db

        path = tmp_path / "macro_bad.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        # 6 rows, but value 일부가 non-coercible 문자열
        with get_db(path) as conn:
            cur = conn.cursor()
            for i, val in enumerate(["abc", 1.0, 2.0, 3.0, 4.0, 5.0]):
                cur.execute(
                    "INSERT INTO macro (date, indicator, value, source) VALUES (?, ?, ?, ?)",
                    (f"2026-04-{20 + i:02d}", "FOO", val, "test"),
                )
            conn.commit()

        # latest = 'abc' → ValueError → None
        assert _load_5d_macro_delta("FOO", db_path=path) is None

    def test_price_delta_returns_none_when_five_back_zero(self, tmp_path, monkeypatch):
        """five_back == 0 → ZeroDivision 회피 None (line 384)."""
        import pandas as pd

        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_price_delta_pct

        path = tmp_path / "price_zero.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        # ORDER BY date DESC LIMIT 6 → oldest = "2026-04-20" → close=0 (five_back)
        rows = []
        for i, close in enumerate([0.0, 100.0, 101.0, 102.0, 103.0, 104.0]):
            rows.append(
                {
                    "date": f"2026-04-{20 + i:02d}",
                    "ticker": "ZERO",
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 100,
                    "adj_close": close,
                }
            )
        # 0 원 종가는 upsert_prices 가 거부한다 — 이미 저장된 손상 행을 재현하려고 SQL 로 직접 넣는다
        with get_db(path) as conn:
            pd.DataFrame(rows).to_sql("prices", conn, if_exists="append", index=False)

        assert _load_5d_price_delta_pct("ZERO", db_path=path) is None

    def test_price_delta_returns_none_when_under_6_rows(self, tmp_path, monkeypatch):
        import pandas as pd

        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_price_delta_pct

        path = tmp_path / "price_short.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        rows = []
        for i, close in enumerate([100.0, 101.0, 102.0]):
            rows.append(
                {
                    "date": f"2026-04-{20 + i:02d}",
                    "ticker": "SHORT",
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 100,
                    "adj_close": close,
                }
            )
        upsert_prices(pd.DataFrame(rows), path)

        assert _load_5d_price_delta_pct("SHORT", db_path=path) is None

    def test_price_delta_returns_normal_pct_when_data_ok(self, tmp_path, monkeypatch):
        """6 rows + non-zero five_back → 정상 % return."""
        import pandas as pd

        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_price_delta_pct

        path = tmp_path / "price_ok.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        rows = []
        for i, close in enumerate([100.0, 100.0, 100.0, 100.0, 100.0, 110.0]):
            rows.append(
                {
                    "date": f"2026-04-{20 + i:02d}",
                    "ticker": "OK",
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 100,
                    "adj_close": close,
                }
            )
        upsert_prices(pd.DataFrame(rows), path)

        # rows ORDER BY date DESC LIMIT 6 → latest=110 (i=5), five_back=100 (i=0)
        result = _load_5d_price_delta_pct("OK", db_path=path)
        assert result == pytest.approx(10.0)

    def test_macro_delta_returns_normal_when_data_ok(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts.postmarket_brief import _load_5d_macro_delta

        path = tmp_path / "macro_ok.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)

        records = [
            {"date": f"2026-04-{20 + i:02d}", "indicator": "BAR", "value": v, "source": "test"}
            for i, v in enumerate([10.0, 11.0, 12.0, 13.0, 14.0, 20.0])
        ]
        upsert_macro(records, path)

        # latest=20, five_back=10 → delta = 10
        result = _load_5d_macro_delta("BAR", db_path=path)
        assert result == pytest.approx(10.0)


class TestWriteBriefBranchCoverage:
    """postmarket_brief.py write_brief 분기 — codecov 갭 (#611)."""

    def test_publish_discord_returns_id_skips_skip_log(self, seeded_db, portfolio_yaml, caplog):
        """postmarket_brief.py 472->475: outbox_id 가 None 이 아니면 'skip' 로그 출력 안 함."""
        from nuri.alerts.postmarket_brief import write_brief

        # _publish_discord 가 outbox_id (str) 반환 → 472 분기 False → 475 로 스킵
        with (
            patch("nuri.agents.discord.outbox._privacy_gate_payload", return_value=[]),
            patch("nuri.agents.discord.outbox.stage_brief", return_value="outbox-uuid-1234"),
            caplog.at_level("INFO"),
        ):
            path = write_brief("us", date="2026-05-01")
        assert path.exists()
        # 'skip' 또는 '미발행' 메시지가 로그에 없어야 함 (472 False 분기 확인)
        assert not any("미발행" in rec.message for rec in caplog.records)

    def test_holdings_no_pnl_match_continues_outer_loop(self):
        """postmarket_brief.py 267->265: actionable row 가 pnl rows 와 매칭 안 되면 inner for 가
        break 없이 종료 → flat_rows 누락 (외부 루프 다음 row 로 진행, #611)."""
        from nuri.alerts.postmarket_brief import _format_markdown

        # holdings 에 AAPL 있지만 pnl rows 에는 다른 ticker → 매칭 실패 시나리오
        macro = {"vix": None, "fear_greed": None, "regime": None}
        holdings = {
            "acct_x": {
                "label": "Acct X",
                "rows": [{"ticker": "AAPL", "account": "acct_x", "qty": 1, "avg_price": 100, "current_price": 100}],
            }
        }
        # pnl["rows"] 는 ZZZ 만 → AAPL 매칭 실패, 267 inner for break 없이 종료 → 265 로 점프
        pnl = {
            "rows": [{"ticker": "ZZZ", "account": "other", "pnl_pct": 1.0, "pnl_abs": 0.0}],
            "total_abs": 0.0,
            "total_pct": 0.0,
        }
        sectors = []
        md = _format_markdown("us", "2026-05-01", macro, holdings, pnl, sectors)
        # holdings flat_rows 가 비어있어 "데이터 없음" 출력 (267->265 분기 확인)
        assert "데이터 없음" in md
        # AAPL holdings 행은 표 안에 없음
        assert "## Holdings" in md


# ─── #596 Phase 3 — retro lessons (similar days + forward outcome + LLM) ──────


class TestRetroLessons:
    """Pattern memory retro: 유사 과거 + 전방 결과 + LLM 합성 (disabled-safe)."""

    def _seed_spy(self, path, start="2026-01-02", n=30, base=500.0, step=1.0):
        import pandas as pd

        from nuri.core.db import upsert_prices

        dates = pd.date_range(start, periods=n, freq="B")
        rows = [
            {
                "ticker": "SPY",
                "date": d.strftime("%Y-%m-%d"),
                "open": base + i * step,
                "high": base + i * step + 1,
                "low": base + i * step - 1,
                "close": base + i * step,
                "volume": 1_000_000,
                "adj_close": base + i * step,
            }
            for i, d in enumerate(dates)
        ]
        upsert_prices(pd.DataFrame(rows), path)

    def test_forward_spy_return_computes_pct(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        self._seed_spy(path, start="2026-01-02", n=10, base=500.0, step=1.0)
        # 1/02 close=500, +2 거래일 close=502 → +0.4%
        r = pmb._forward_spy_return("2026-01-02", days=2, db_path=path)
        assert r is not None and abs(r - 0.4) < 0.01

    def test_forward_spy_return_none_when_insufficient(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        self._seed_spy(path, start="2026-01-02", n=3, base=500.0)
        assert pmb._forward_spy_return("2026-01-02", days=7, db_path=path) is None

    def test_retro_empty_when_no_similar_days(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        feats = {"regime": "bull_low_vol", "vix": 16.0, "fear_greed": 60.0}
        assert pmb._generate_retro_lessons("us", "2026-06-01", feats, db_path=path) == []

    def test_retro_deterministic_summary_with_outcomes(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db, upsert_postmortem

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        self._seed_spy(path, start="2026-01-02", n=30, base=500.0, step=1.0)
        # 유사 과거 2건 — 같은 session/regime, 전방 SPY 데이터 충분한 초반 날짜
        for d in ("2026-01-05", "2026-01-06"):
            upsert_postmortem(
                date=d,
                session="us",
                regime="bull_low_vol",
                vix=16.0,
                fear_greed=60.0,
                vix_5d_delta=-1.0,
                fg_5d_delta=5.0,
                spy_5d_delta=1.0,
                top_sector_delta_pct=1.5,
                holdings_total_pnl_pct=2.0,
                db_path=path,
            )
        feats = {
            "regime": "bull_low_vol",
            "vix": 16.0,
            "fear_greed": 60.0,
            "vix_5d_delta": -1.0,
            "fg_5d_delta": 5.0,
            "spy_5d_delta": 1.0,
            "top_sector_delta_pct": 1.5,
            "holdings_total_pnl_pct": 2.0,
        }
        with patch.dict("os.environ", {"OLLAMA_HOST": ""}):  # LLM off → deterministic only
            lessons = pmb._generate_retro_lessons("us", "2026-06-01", feats, db_path=path)
        assert lessons and "유사 2건" in lessons[0] and "SPY 중앙값" in lessons[0]

    def test_retro_without_forward_outcomes_skips_the_headline(self, tmp_path, monkeypatch):
        """유사일은 있는데 전방 SPY 가 없으면 헤드라인을 만들지 않는다 — 빈 목록의 중앙값은
        StatisticsError 다. 정성 합성은 공개 필드만 받아 그대로 진행한다."""
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db, upsert_postmortem

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        upsert_postmortem(
            date="2026-01-05",
            session="us",
            regime="bull_low_vol",
            vix=16.0,
            fear_greed=60.0,
            vix_5d_delta=-1.0,
            fg_5d_delta=5.0,
            spy_5d_delta=1.0,
            top_sector_delta_pct=1.5,
            holdings_total_pnl_pct=2.0,
            db_path=path,
        )
        seen = []
        monkeypatch.setattr(
            pmb, "_synthesize_retro_llm", lambda features, enriched: seen.append((features, enriched)) or ["💡 llm"]
        )
        feats = {
            "regime": "bull_low_vol",
            "vix": 16.0,
            "fear_greed": 60.0,
            "vix_5d_delta": -1.0,
            "fg_5d_delta": 5.0,
            "spy_5d_delta": 1.0,
            "top_sector_delta_pct": 1.5,
            "holdings_total_pnl_pct": 2.0,
        }

        lessons = pmb._generate_retro_lessons("us", "2026-06-01", feats, db_path=path)

        assert lessons == ["💡 llm"]
        ((features, enriched),) = seen
        assert features == {"vix": 16.0, "fear_greed": 60.0, "regime": "bull_low_vol"}
        assert [fwd for _, fwd in enriched] == [None]

    def test_synthesize_retro_llm_disabled_safe(self, monkeypatch):
        """OLLAMA_HOST 를 지우지 않고 빈 값으로 둔다 (#1781).

        `nuri.llm.report` 는 import 될 때 `load_dotenv()` 를 부른다. 그 import 가 이 테스트 안에서
        처음 일어나면 개발 머신의 `.env` 가 지운(delenv) OLLAMA_HOST 를 되살리고, 로컬 Ollama 가 떠
        있으면 실제 모델이 교훈을 돌려줘 실패했다 — CI 엔 `.env` 가 없어 초록이었다. python-dotenv 는
        이미 있는 키를 덮지 않으므로 빈 값은 되살아나지 않는다. 아래는 그 상황을 결정적으로 재현한다:
        `.env` 대신 가짜 `load_dotenv`, 로컬 모델 대신 가짜 HTTP 응답. `delenv` 로 되돌리면 실패한다.
        """
        import os
        import sys
        import types

        import dotenv
        import requests

        import nuri.llm as llm_pkg
        import nuri.llm.report as original_report  # 원래 모듈을 먼저 확보한다 (아래 teardown 참고)
        from nuri.alerts import postmarket_brief as pmb

        # report 가 이 테스트 안에서 처음 import 되게 한다. 원래 모듈을 위에서 확보해 두었으므로 teardown 이
        # 늘 그것으로 되돌린다 — 없던 상태에서 지우면 새로 import 된 모듈이 남는다 (Codex 리뷰).
        monkeypatch.delitem(sys.modules, "nuri.llm.report")
        monkeypatch.setattr(llm_pkg, "report", original_report)
        monkeypatch.setattr(
            dotenv, "load_dotenv", lambda *a, **k: bool(os.environ.setdefault("OLLAMA_HOST", "http://localhost:11434"))
        )
        reply = types.SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"response": "- 변동성 낮을 때 추격 자제"}
        )
        monkeypatch.setattr(requests, "post", lambda *a, **k: reply)

        monkeypatch.setenv("OLLAMA_HOST", "")
        out = pmb._synthesize_retro_llm({"vix": 16}, [({"date": "2026-01-05", "vix": 16}, 1.2)])
        assert out == []

    def test_synthesize_retro_llm_parses_ollama(self, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
        enriched: list[tuple[dict[str, Any], float | None]] = [
            ({"date": "2026-01-05", "vix": 16, "fear_greed": 60, "regime": "bull"}, 1.2)
        ]
        with patch("nuri.llm.report._generate_ollama", return_value="- 변동성 낮을 때 추격 자제\n- 눌림목 분할 진입"):
            out = pmb._synthesize_retro_llm({"vix": 16, "fear_greed": 60, "regime": "bull"}, enriched)
        assert len(out) == 2 and out[0].startswith("💡") and "추격 자제" in out[0]

    def test_retro_surfaces_in_markdown_and_persists(self, tmp_path, monkeypatch):
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db, query, upsert_macro, upsert_postmortem, upsert_prices

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        monkeypatch.setattr(pmb, "__file__", str(tmp_path / "nuri" / "alerts" / "postmarket_brief.py"))
        self._seed_spy(path, start="2026-01-02", n=40, base=500.0, step=1.0)
        upsert_macro([{"indicator": "vix", "date": "2026-02-02", "value": 16.0, "source": "t"}], path)
        for d in ("2026-01-05", "2026-01-06"):
            upsert_postmortem(
                date=d,
                session="us",
                regime=None,
                vix=16.0,
                fear_greed=None,
                spy_5d_delta=1.0,
                holdings_total_pnl_pct=0.0,
                db_path=path,
            )
        with (
            patch.dict("os.environ", {"OLLAMA_HOST": ""}),
            patch("nuri.alerts.postmarket_brief._publish_discord", return_value=None),
        ):
            out_path = pmb.write_brief("us", date="2026-02-02", db_path=path)
        md = out_path.read_text()
        assert "📚 Retro" in md
        row = query("SELECT retro_lessons FROM market_postmortem WHERE date='2026-02-02'", db_path=path)
        assert row and row[0]["retro_lessons"] and "SPY 중앙값" in row[0]["retro_lessons"]

    def test_synthesize_retro_llm_empty_response_safe(self, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
        enriched: list[tuple[dict[str, Any], float | None]] = [
            ({"date": "2026-01-05", "vix": 16, "fear_greed": 60, "regime": "bull"}, 1.2)
        ]
        with patch("nuri.llm.report._generate_ollama", return_value="   "):
            assert pmb._synthesize_retro_llm({"vix": 16}, enriched) == []

    def test_synthesize_retro_llm_no_outcomes_safe(self, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
        # 전방 결과(fwd) 전부 None → 보낼 라인 없음 → []
        assert pmb._synthesize_retro_llm({"vix": 16}, [({"date": "2026-01-05"}, None)]) == []

    def test_synthesize_retro_llm_exception_safe(self, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
        enriched: list[tuple[dict[str, Any], float | None]] = [
            ({"date": "2026-01-05", "vix": 16, "fear_greed": 60, "regime": "bull"}, 1.2)
        ]
        with patch("nuri.llm.report._generate_ollama", side_effect=RuntimeError("ollama down")):
            assert pmb._synthesize_retro_llm({"vix": 16}, enriched) == []

    def test_retro_find_similar_exception_safe(self, tmp_path, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        with patch("nuri.core.db.find_similar_days", side_effect=RuntimeError("db gone")):
            assert pmb._generate_retro_lessons("us", "2026-06-01", {"vix": 16}, db_path=tmp_path / "x.db") == []

    def test_forward_spy_return_none_on_zero_base(self, tmp_path, monkeypatch):
        import pandas as pd

        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb

        path = tmp_path / "z.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        dates = pd.date_range("2026-01-02", periods=5, freq="B")
        rows = [
            {
                "ticker": "SPY",
                "date": d.strftime("%Y-%m-%d"),
                "open": 0,
                "high": 0,
                "low": 0,
                "close": 0.0,
                "volume": 1,
                "adj_close": 0.0,
            }
            for d in dates
        ]
        # 0 원 종가는 upsert_prices 가 거부한다 — 이미 저장된 손상 행을 재현하려고 SQL 로 직접 넣는다
        with get_db(path) as conn:
            pd.DataFrame(rows).to_sql("prices", conn, if_exists="append", index=False)
        assert pmb._forward_spy_return("2026-01-02", days=2, db_path=path) is None

    def test_write_brief_survives_retro_failure(self, seeded_db, portfolio_yaml, tmp_path, monkeypatch):
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setattr(pmb, "__file__", str(tmp_path / "nuri" / "alerts" / "postmarket_brief.py"))
        with (
            patch("nuri.alerts.postmarket_brief._generate_retro_lessons", side_effect=RuntimeError("boom")),
            patch("nuri.alerts.postmarket_brief._publish_discord", return_value=None),
        ):
            out_path = pmb.write_brief("us", date="2026-05-01", db_path=seeded_db)
        assert out_path.exists()  # 브리프 자체는 생성 (retro 실패 무관)

    def test_ollama_host_local_guard(self, monkeypatch):
        """STRATEGY §4.4.3 — 비-localhost OLLAMA_HOST 는 거부 (egress 방어)."""
        # 술어 모듈을 env 를 지우기 **전에** 올린다 (#1689). `_ollama_host_is_local()` 이 처음 부를 때
        # `nuri.llm.report` 를 import 하는데, 그 import 가 레포 .env 를 읽어 지운 OLLAMA_HOST 를 되살린다 —
        # .env 가 있는 로컬에서만, 그리고 다른 테스트가 먼저 import 하지 않았을 때만 FAIL 이었다.
        import nuri.llm.report  # noqa: F401
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.delenv("OLLAMA_HOST", raising=False)
        assert pmb._ollama_host_is_local() is False
        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")
        assert pmb._ollama_host_is_local() is True
        monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
        assert pmb._ollama_host_is_local() is True
        # 비-localhost → 거부 (외부 유출 방어)
        monkeypatch.setenv("OLLAMA_HOST", "http://remote-host.example.com:11434")
        assert pmb._ollama_host_is_local() is False

    def test_synthesize_retro_llm_blocks_nonlocal_host(self, monkeypatch):
        """비-localhost host 면 _generate_ollama 호출 자체가 안 일어남 (egress 차단)."""
        from nuri.alerts import postmarket_brief as pmb

        monkeypatch.setenv("OLLAMA_HOST", "http://attacker.example.com:11434")
        enriched: list[tuple[dict[str, Any], float | None]] = [
            ({"date": "2026-01-05", "vix": 16, "fear_greed": 60, "regime": "bull"}, 1.2)
        ]
        with patch("nuri.llm.report._generate_ollama") as gen:
            out = pmb._synthesize_retro_llm({"vix": 16}, enriched)
        assert out == []
        gen.assert_not_called()

    def test_retro_strips_sensitive_fields_before_llm(self, tmp_path, monkeypatch):
        """find_similar_days(SELECT *) 의 holdings_pnl blob 이 LLM 데이터 흐름에 안 들어감."""
        import nuri.core.db as db_mod
        from nuri.alerts import postmarket_brief as pmb
        from nuri.core.db import init_db, upsert_postmortem

        path = tmp_path / "r.db"
        init_db(path)
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        self._seed_spy(path, start="2026-01-02", n=30, base=500.0, step=1.0)
        upsert_postmortem(
            date="2026-01-05",
            session="us",
            regime="bull",
            vix=16.0,
            fear_greed=60.0,
            holdings_pnl={"rows": [{"ticker": "SECRET_TICKER", "account": "SECRET_ACCT", "pnl_abs": 99999}]},
            spy_5d_delta=1.0,
            holdings_total_pnl_pct=12.3,
            db_path=path,
        )
        captured = {}
        monkeypatch.setenv("OLLAMA_HOST", "http://localhost:11434")

        def _fake(prompt):
            captured["prompt"] = prompt
            return "- 교훈1"

        feats = {"regime": "bull", "vix": 16.0, "fear_greed": 60.0, "spy_5d_delta": 1.0, "holdings_total_pnl_pct": 12.3}
        with patch("nuri.llm.report._generate_ollama", side_effect=_fake):
            pmb._generate_retro_lessons("us", "2026-06-01", feats, db_path=path)
        # 개인 보유/account/PnL 이 prompt 에 절대 미포함
        assert "SECRET_TICKER" not in captured.get("prompt", "")
        assert "SECRET_ACCT" not in captured.get("prompt", "")
        assert "99999" not in captured.get("prompt", "")
        assert "12.3" not in captured.get("prompt", "")


# ─── #571 장마감 요약 카드 (구 렌더러가 `? | INFO` 로 버리던 자리) ──────────────


def _summary_payload(
    session: Literal["kr", "us"] = "kr",
    vix_delta: float | None = 1.3,
    pnl_pct: float = -2.1,
    sector: tuple[str, float] | None = ("XLK", 0.8),
):
    from nuri.alerts import postmarket_brief as pmb

    macro = {"vix": {"delta": vix_delta}} if vix_delta is not None else {}
    sectors = [{"ticker": sector[0], "delta_pct": sector[1]}] if sector else []
    return pmb._build_summary_payload(session, macro, {"total_pct_weighted": pnl_pct}, sectors)


def test_market_close_summary_no_longer_renders_as_question_mark():
    """회귀 잠금 — 장마감 요약이 `? | INFO` 한 줄로 유실되던 버그 (#571).

    payload 키(session/vix_delta/total_pnl_pct/top_sector)가 전부 렌더러
    화이트리스트 밖이라 내용이 통째로 버려졌다. `summary` 를 지우면 다시 FAIL.
    """
    from nuri.agents.discord.outbox import _format_event_line

    line = _format_event_line(_summary_payload())

    assert not line.startswith("?")
    assert "장마감" in line
    assert "PnL" in line
    assert "VIX" in line
    assert "XLK" in line


def test_market_close_summary_passes_its_own_privacy_gate():
    """summary 문자열이 privacy gate 를 통과해야 한다 — 아니면 발행이 조용히 멈춘다.

    `_publish_discord` 는 gate 위반 시 publish 를 abort 하고 경고 로그만 남긴다
    (fail-closed). 티커 바로 뒤에 부호 붙은 %를 쓰면 장마감 브리프 전체가 증발한다.
    """
    from nuri.agents.discord.outbox import _privacy_gate_payload

    for sector_delta in (0.8, -1.2):
        payload = _summary_payload(sector=("XLK", sector_delta))
        assert _privacy_gate_payload(payload) == []


def test_market_close_summary_omits_missing_parts_without_crashing():
    line = _summary_payload(vix_delta=None, sector=None)["summary"]

    assert "VIX" not in line and "섹터" not in line
    assert "PnL" in line


def test_kr_close_uses_dated_market_and_fx_context():
    from nuri.alerts.postmarket_brief import _build_summary_payload

    payload = _build_summary_payload(
        "kr",
        {
            "spy": {"delta_pct": -1.2, "date": "2026-12-01"},
            "usd_krw": {"value": 1400.0, "date": "2026-12-02"},
        },
        {},
        [],
    )
    assert payload["summary"].splitlines()[0] == "미장 SPY 하락 1.2% (2026-12-01) · USD/KRW 1,400.0 (2026-12-02)"


def test_close_summary_distinguishes_missing_positions_from_flat_returns():
    from nuri.alerts.postmarket_brief import _build_summary_payload, _compute_holdings_pnl

    def summary(rows):
        return _build_summary_payload("kr", {}, _compute_holdings_pnl({"synthetic": {"rows": rows}}), [])

    valid = {"ticker": "SYNTH", "qty": 1, "close": 100, "prev_close": 100}
    missing = {**valid, "prev_close": None}
    assert "보유 포지션 없음" in summary([])["summary"]
    assert summary([valid])["total_pnl_pct"] == 0
    partial = summary([valid, missing])
    assert partial["total_pnl_pct"] is None
    assert "보유 PnL 미확인 (가격 확보 1/2)" in partial["summary"]


def test_kr_close_does_not_present_prior_session_price_as_today():
    from nuri.alerts.postmarket_brief import _build_summary_payload, _compute_holdings_pnl

    holdings = {
        "synthetic": {
            "rows": [{"ticker": "SYNTH", "qty": 1, "close": 105, "prev_close": 100, "price_date": "2026-12-01"}]
        }
    }
    pnl = _compute_holdings_pnl(holdings, expected_price_date="2026-12-02")
    payload = _build_summary_payload("kr", {}, pnl, [])
    assert payload["total_pnl_pct"] is None
    assert "가격 확보 0/1" in payload["summary"]


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("2026-05-01", "17시 전 확인 · 계좌 손절선 이탈 및 위험 경보"),
        ("2026-05-04", "17시 전 확인 · 당일 종가 누락 또는 지연 여부"),
    ],
)
def test_kr_brief_cycle_stages_and_renders_check(seeded_db, portfolio_yaml, day, expected):
    import json

    from nuri.agents.discord.outbox import bucket_brief_digest
    from nuri.alerts.postmarket_brief import write_brief
    from nuri.core.db import query

    with patch("nuri.alerts.postmarket_brief._generate_retro_lessons", return_value=[]):
        write_brief("kr", date=day, db_path=seeded_db)
    rows = query(
        "SELECT payload_json FROM discord_outbox WHERE dedupe_key=?",
        (f"postmarket-kr-{day}",),
        db_path=seeded_db,
    )
    assert len(rows) == 1
    digest = bucket_brief_digest([json.loads(rows[0]["payload_json"])])
    assert expected in digest["fields"][0]["value"]
