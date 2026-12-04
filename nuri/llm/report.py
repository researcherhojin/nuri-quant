"""
LLM 리포트 생성기 — SIEGE Certification 패턴 적용.

생성 경로 (우선순위 순) — **로컬 전용**. 리포트 입력은 종목별 손익·매도 금액을 담은 포트폴리오
데이터(Tier 2)라 외부 LLM 으로 보내지 않는다 (STRATEGY §4.4.3, 2026-10-08 OpenAI 경로 폐지):
1. llama.cpp GGUF 로컬 모델 — `LLAMA_MODEL_PATH` 설정 시 사용
2. Strata — 맥북의 로컬 실행기가 설치된 경우
3. Ollama HTTP API — `OLLAMA_HOST`(localhost 만) 설정 시 사용

모든 경로에서 동일한 파이프라인:
1. Gate 검증 → 데이터 완성도 확인
2. 전체 데이터 소스 수집 → 구조화된 컨텍스트
3. LLM 생성 → 자연어 리포트
4. Output Validation → 환각 검증 (입력에 없는 숫자/티커 감지)
5. 면책 조항 + 데이터 완성도 경고 자동 첨부

사용법:
    python -m nuri.llm.report
"""

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field, fields
from typing import cast

import requests
from dotenv import load_dotenv

from nuri.core.brief_scope import brief_scope
from nuri.core.timezone import today_kst
from nuri.llm import local_client as lc
from nuri.llm import strata_client as strata

load_dotenv()

logger = logging.getLogger(__name__)

# ─── Local backends (portfolio data never leaves the machine) ───
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "")  # empty = disabled
# 기본값과 `.env` 의 값은 두 기기(MBP·mini)에 실제로 설치된 모델이어야 한다 — 배포가 MBP 의 `.env` 를
# mini 로 복사하므로 한 값이 두 기기에 같이 쓰인다. qwen3.8:27b 가 그 값이던 동안 mini 에는 그 모델이 없어
# 회고 합성이 매번 404 였다 (2026-10-27 mini 로그 12건 전부 404). gemma4:26b-a4b-it-qat(16GB, MoE 4B 활성)은
# 두 기기에 설치돼 있고 리포트 검증 8/8 섹션 · 경고 0 (MBP 3회 17–23초, mini 2회 33–54초, swap 0).
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:26b-a4b-it-qat")
LLAMA_MODEL_PATH = os.getenv("LLAMA_MODEL_PATH", "")  # GGUF path

DISCLAIMER = (
    "⚠️ 본 리포트는 Nuri-Quant 시스템이 수집한 데이터와 AI(LLM)가 생성한 분석입니다. "
    "투자 조언이 아니며, 모든 투자 결정과 그에 따른 책임은 투자자 본인에게 있습니다. "
    "과거 성과는 미래 수익을 보장하지 않습니다."
)

SYSTEM_PROMPT = """당신은 Nuri-Quant 투자 분석 리포트 작성 전문가입니다.
한국어로 작성하세요. /no_think

규칙:
1. [DATA]에 있는 수치만 사용. 없는 숫자 생성 금지.
2. "~할 것으로 보입니다" 같은 예측 표현 금지. 사실 기반만.
3. drift: critical/degrading 시그널은 ⚠️ 경고.
4. 충돌(conflict) 종목은 "관망 권장".
5. 종목은 [DATA]에 적힌 표기 그대로 쓴다 (예: 005930.KS, TSLA). 접미사(.KS)를 떼거나 회사명으로 바꾸지 않는다.
6. [DATA]에 없는 종목·티커·약어를 새로 쓰지 않는다. 지표 약어는 [DATA]에 나온 것만 쓰고, 없으면 한국어 이름으로 풀어 쓴다.

리포트 구조 (이 구조를 정확히 따르세요):

## 1. 데이터 완성도
Gate 상태 1~2문장.

## 2. 시장 환경
레짐 + VIX + Fear&Greed + 매크로 스코어. 2~3문장.

## 3. 리스크 현황
Sharpe, VaR, MDD, 손절 경고. 2~3문장.

## 4. 시그널 신뢰도
drift 상태별 시그널 정리. 최근 부진한 시그널 경고.

## 5. 매매 후보
상위 3~5건. 충돌 종목 표시. 외부 데이터(TipRanks/Dataroma) 반영.

## 6. 리밸런스 필요 사항
규칙 위반 종목 + 매도 수량 + 회수 금액.

## 7. 전략 요약
포지션 사이징, 추천/회피 시그널, 방어 섹터.

## 8. 주의사항
충돌, drift, 데이터 부족 경고."""


@dataclass
class ReportContext:
    """LLM에 전달하는 구조화된 컨텍스트."""

    gate_summary: str
    gate_score: float  # 0~1
    regime_section: str
    macro_section: str
    risk_section: str
    candidates_section: str
    conflicts_section: str
    drift_section: str
    consensus_section: str
    strategy_section: str
    external_section: str = ""  # 외부 데이터 요약
    rebalance_section: str = ""  # 리밸런스 어드바이저 요약
    known_tickers: set[str] = field(default_factory=set)
    known_numbers: set[str] = field(default_factory=set)


def format_agent_summary(verdicts) -> str:
    """LLM 에 넘길 에이전트 요약 — 자리표시자를 **표로 넘기지 않는다** (#1436).

    `name=HOLD` 로 넘기면 LLM 이 그걸 진짜 표로 읽는다. 바로 옆 동의율은 이미 기권·
    degraded 를 뺀 값이라, 넘기는 순간 프롬프트가 자기모순을 담는다 — 10 표처럼 보이는데
    동의율은 6 표 기준이다. 자리표시자를 지우지는 않는다: "이 에이전트는 의견이 없었다" 도
    LLM 이 알아야 할 사실이고, 지우면 패널이 왜 좁은지 설명이 사라진다.
    """
    return ", ".join(
        f"{v.agent_name}={'의견없음' if v.abstained else '미산출' if v.degraded else v.action}" for v in verdicts
    )


def gather_context(db_path=None) -> ReportContext:
    """모든 데이터 소스를 수집하여 구조화된 컨텍스트 생성. 한 브리프 = 한 범위 — 가중치·레짐은 1회 (#1499)."""
    with brief_scope():
        return _gather_context(db_path)


def _gather_context(db_path=None) -> ReportContext:
    known_tickers = set()
    known_numbers = set()

    def _track(text: str) -> str:
        """텍스트에서 티커와 숫자를 추출하여 검증용 세트에 추가."""
        # 숫자 추출 (소수점 포함)
        for m in re.findall(r"\d+\.?\d*", text):
            known_numbers.add(m)
        return text

    # ── 1. Gate ──
    gate_summary = "Gate 정보 없음"
    gate_score = 0.0
    try:
        from nuri.trading.engine.gate import check_all_gates

        gates = check_all_gates(db_path)
        lines = []
        total_pass = total_all = 0
        for phase, result in gates.items():
            status = "READY" if result.ready else "BLOCKED"
            lines.append(f"  {phase}: {status} ({result.passed}/{result.total})")
            total_pass += result.passed
            total_all += result.total
            for c in result.conditions:
                if not c.passed:
                    lines.append(f"    - FAIL: {c.description} → {c.detail}")
        gate_score = total_pass / total_all if total_all > 0 else 0
        gate_summary = _track(f"데이터 완성도: {total_pass}/{total_all} ({gate_score:.0%})\n" + "\n".join(lines))
    except Exception:
        # Avoid leaking exception details to API responses (CodeQL py/stack-trace-exposure).
        logger.exception("Gate 검증 실패")
        gate_summary = "Gate 검증 실패 (자세한 내용은 서버 로그 참고)"

    # ── 2. Regime ──
    regime_section = "레짐 데이터 없음"
    try:
        from nuri.quant.regime.classifier import classify_regime

        regime = classify_regime(db_path=db_path)
        if regime:
            d = regime.details
            th = d.get("thresholds", {})
            regime_section = _track(
                f"레짐: {regime.regime} (신뢰도 {regime.confidence:.0%})\n"
                f"SPY: ${d['spy_close']:,.2f}, SMA50: ${d['sma50']:,.2f}, SMA200: ${d['sma200']:,.2f}\n"
                f"SMA Gap: {d['sma_diff_pct']:+.1f}%\n"
                f"VIX: {d.get('vix', 'N/A')}, Fear&Greed: {d.get('fear_greed', 'N/A')}, RSI: {d.get('rsi', 'N/A')}\n"
                f"동적 임계값 — VIX th: {th.get('vix_threshold', 'N/A')}, "
                f"Sideways: ±{th.get('sideways_pct', 'N/A')}%, BB Width th: {th.get('bb_width_threshold', 'N/A')}"
            )
    except Exception:
        pass

    # ── 3. Macro ──
    macro_section = "매크로 데이터 없음"
    try:
        from nuri.quant.regime.macro_score import compute_macro_score

        macro = compute_macro_score(db_path=db_path)
        det = macro.details
        macro_section = _track(
            f"매크로 스코어: {macro.total_score:.0f}/100 ({macro.interpretation})\n"
            f"  수익률곡선: {macro.yield_curve_score:.0f} (2Y-10Y: {det.get('spread', 'N/A')})\n"
            f"  3M-10Y: {macro.yield_spread_3m10y_score:.0f} (spread: {det.get('spread_3m10y', 'N/A')})\n"
            f"  VIX: {macro.vix_score:.0f} ({det.get('vix', 'N/A')})\n"
            f"  Put/Call: {macro.put_call_ratio_score:.0f} (PCR: {det.get('put_call_ratio', 'N/A')})\n"
            f"  심리: {macro.sentiment_score:.0f} (F&G: {det.get('fear_greed', 'N/A')})\n"
            f"  고용: {macro.employment_score:.0f} (실업률: {det.get('unemployment', 'N/A')})\n"
            f"  물가: {macro.inflation_score:.0f} (CPI: {det.get('cpi_yoy', 'N/A')})\n"
            f"  통화: {macro.monetary_score:.0f} (FFR: {det.get('fed_funds', 'N/A')})"
        )
    except Exception:
        pass

    # ── 4. Risk ──
    risk_section = "리스크 데이터 없음"
    try:
        from nuri.analysis.risk import analyze_risk

        metrics = analyze_risk(db_path=db_path)
        if metrics:
            if metrics.get("status") == "NOT_MEASURABLE":
                risk_section = metrics["reason"]
            else:
                sharpe = metrics.get("sharpe_ratio", "N/A")
                mdd = metrics.get("max_drawdown_pct", "N/A")
                var95 = metrics.get("var_95_daily_pct", "N/A")
                cvar95 = metrics.get("cvar_95_daily_pct", "N/A")
                risk_section = _track(f"Sharpe: {sharpe}, MDD: {mdd}%\nVaR(95%): {var95}%, CVaR(95%): {cvar95}%")
            alerts = metrics.get("stop_loss_alerts", [])
            if alerts:
                for a in alerts:
                    known_tickers.add(a["ticker"])
                    risk_section += _track(f"\n  손절선 경고: {a['ticker']} {a['pnl_pct']:+.1f}%")
    except Exception:
        pass

    # ── 5. Candidates (drift + conflict + tier 반영) ──
    candidates_section = "매매 후보 없음"
    candidates = (
        None  # 섹션 6(conflicts)이 재사용한다 — 스크리너는 signal backtest 라 두 번 돌리면 브리프 비용이 두 배 (#1496)
    )
    try:
        from nuri.trading.recommend.candidates import (
            TIER_ACTIONABLE,
            TIER_ADVISORY,
            TIER_AVOID,
            screen_candidates,
        )

        candidates = screen_candidates(lookback_days=5, db_path=db_path)
        # B-2-ext: tier 분리 — actionable 만 "추천", advisory/avoid 는 disclosure.
        # A-6: dataclass default 덕분에 `c.tier` 는 항상 존재 — defensive getattr 제거.
        actionable = [c for c in candidates if c.tier == TIER_ACTIONABLE and c.regime_fit]
        advisory = [c for c in candidates if c.tier == TIER_ADVISORY and c.regime_fit]
        avoid = [c for c in candidates if c.tier == TIER_AVOID and c.regime_fit]
        a_buys = [c for c in actionable if c.direction == "BUY"]
        a_sells = [c for c in actionable if c.direction == "SELL"]

        lines = [
            f"Actionable: BUY {len(a_buys)}건, SELL {len(a_sells)}건 / "
            f"Advisory {len(advisory)}건 / Avoid {len(avoid)}건"
        ]
        for c in (a_buys + a_sells)[:10]:
            known_tickers.add(c.ticker)
            flags = []
            if c.drift_status in ("critical", "degrading"):
                flags.append(f"drift:{c.drift_status}")
            if c.conflict:
                flags.append("충돌")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            stats_str = f"승률 {c.win_rate:.0%}, PF {c.profit_factor:.1f}"
            lines.append(
                f"  ✅ {c.direction} {c.ticker}: {c.signal_id} (신뢰도 {c.confidence:.0f}, {stats_str}){flag_str}"
            )
        if advisory:
            lines.append("\n  — Advisory (unscored/low-sample, 참고만): —")
            for c in advisory[:5]:
                known_tickers.add(c.ticker)
                lines.append(f"  ⚠️  {c.direction} {c.ticker}: {c.signal_id} — {c.notes}")
        if avoid:
            lines.append("\n  — Avoid (negative-edge 시그널, 독립 행동 금지): —")
            for c in avoid[:5]:
                lines.append(f"  🚫 {c.direction} {c.ticker}: {c.signal_id} (PF={c.profit_factor:.2f})")
        candidates_section = _track("\n".join(lines))
    except Exception:
        pass

    # ── 6. Conflicts ──
    conflicts_section = "충돌 없음"
    try:
        from nuri.trading.engine.conflicts import detect_conflicts

        conflicts = detect_conflicts(candidates=candidates, db_path=db_path)  # None 이면 conflicts 가 직접 스크린한다
        if conflicts:
            lines = [f"시그널 충돌 {len(conflicts)}건:"]
            for cf in conflicts:
                known_tickers.add(cf.ticker)
                lines.append(
                    f"  {cf.ticker}: {cf.conflict_type} ({cf.severity}) "
                    f"— BUY({','.join(cf.buy_signals)}) vs SELL({','.join(cf.sell_signals)})"
                    f"\n    → {cf.recommendation}"
                )
            conflicts_section = _track("\n".join(lines))
    except Exception:
        pass

    # ── 7. Learning Memory Drift ──
    drift_section = "성과 변화 데이터 없음"
    try:
        from nuri.trading.engine.memory import detect_drift

        drifts = detect_drift(db_path=db_path)
        if drifts:
            lines = ["시그널 성과 변화 (전체 기간 vs 최근 90일):"]
            for d in drifts:
                lines.append(
                    f"  {d.signal_id}: {d.status} "
                    f"(전체 {d.all_time_wr:.0%} → 최근 {d.recent_wr:.0%}, {d.drift_pct:+.1f}%)"
                )
            critical = [d for d in drifts if d.status in ("critical", "degrading")]
            if critical:
                lines.append(f"  ⚠ 성과 급락 시그널: {', '.join(d.signal_id for d in critical)}")
            drift_section = _track("\n".join(lines))
    except Exception:
        pass

    # ── 8. Multi-Agent Consensus ──
    consensus_section = "에이전트 합의 데이터 없음"
    try:
        from nuri.trading.agents.consensus import analyze_portfolio as agent_analyze

        results = agent_analyze(db_path=db_path)
        if results:
            lines = [f"멀티 에이전트 합의 ({len(results)}종목):"]
            for r in sorted(results, key=lambda x: x.final_confidence, reverse=True)[:10]:
                known_tickers.add(r.ticker)
                agent_summary = format_agent_summary(r.verdicts)
                lines.append(
                    f"  {r.ticker}: {r.final_action} (신뢰도 {r.final_confidence:.0f}, "
                    f"동의율 {r.agreement_rate:.0%}) [{agent_summary}]"
                )
                if r.dissent:
                    for d in r.dissent[:1]:
                        lines.append(f"    반대: {d}")
            consensus_section = _track("\n".join(lines))
    except Exception:
        pass

    # ── 9. Strategy ──
    strategy_section = "전략 데이터 없음"
    try:
        from nuri.quant.regime.strategy_map import map_regime_to_strategy

        rec = map_regime_to_strategy(db_path=db_path)
        if rec:
            strategy_section = _track(
                f"포지션: {rec.position_sizing}\n"
                f"추천 시그널: {', '.join(rec.recommended_signals) or '없음'}\n"
                f"회피 시그널: {', '.join(rec.avoid_signals) or '없음'}\n"
                f"선호 섹터: {', '.join(rec.sector_preference)}\n"
                f"근거: {rec.notes}"
            )
    except Exception:
        pass

    # ── 10. 외부 데이터 요약 ──
    external_section = "외부 데이터 없음"
    try:
        from nuri.collectors.external import get_external_summary

        ext_summary = get_external_summary(db_path)
        if ext_summary["total_records"] > 0:
            lines = [f"총 {ext_summary['total_records']}건 ({len(ext_summary['sources'])}개 소스)"]
            for s in ext_summary["sources"]:
                lines.append(f"  {s['source']}: {s['tickers']}종목 {s['records']}건 ({s['latest_date']})")
            external_section = _track("\n".join(lines))
    except Exception:
        pass

    # ── 11. 리밸런스 어드바이저 ──
    rebalance_section = "리밸런스 데이터 없음"
    try:
        from nuri.analysis.rebalance_advisor import generate_advisor_report

        report = generate_advisor_report(db_path)
        if report["total_violations"] > 0:
            lines = [
                f"위반 {report['total_violations']}건 (critical {report['violations_by_severity'].get('critical', 0)}건)"
            ]
            lines.append(f"총 회수 가능: ${report['total_recovery_usd']:,.0f}")
            for a in report["actions"][:5]:
                lines.append(f"  {a['ticker']}: {a['reason']} (${a['sell_value_usd']:,.0f})")
            rebalance_section = _track("\n".join(lines))
    except Exception:
        pass

    return ReportContext(
        gate_summary=gate_summary,
        gate_score=gate_score,
        regime_section=regime_section,
        macro_section=macro_section,
        risk_section=risk_section,
        candidates_section=candidates_section,
        conflicts_section=conflicts_section,
        drift_section=drift_section,
        consensus_section=consensus_section,
        strategy_section=strategy_section,
        external_section=external_section,
        rebalance_section=rebalance_section,
        known_tickers=known_tickers,
        known_numbers=known_numbers,
    )


def _build_user_payload(ctx: ReportContext) -> str:
    """OpenAI 스타일 user content: SYSTEM 은 별도 role, DATA만 여기에."""
    return (
        f"[DATA]\n"
        f"## 1. 데이터 완성도\n{ctx.gate_summary}\n\n"
        f"## 2. 시장 레짐\n{ctx.regime_section}\n\n"
        f"## 3. 매크로\n{ctx.macro_section}\n\n"
        f"## 4. 리스크\n{ctx.risk_section}\n\n"
        f"## 5. 시그널 성과 변화 (Learning Memory)\n{ctx.drift_section}\n\n"
        f"## 6. 매매 후보\n{ctx.candidates_section}\n\n"
        f"## 7. 시그널 충돌\n{ctx.conflicts_section}\n\n"
        f"## 8. 멀티 에이전트 합의\n{ctx.consensus_section}\n\n"
        f"## 9. 전략\n{ctx.strategy_section}\n\n"
        f"## 10. 외부 데이터 (TipRanks, Dataroma, ARK 등)\n{ctx.external_section}\n\n"
        f"## 11. 리밸런스 어드바이저\n{ctx.rebalance_section}\n"
        f"[/DATA]\n\n"
        f"위 [DATA]만을 근거로 오늘의 투자 리포트를 작성하세요. "
        f"외부 데이터(섹션 10)와 리밸런스(섹션 11)도 반드시 반영하세요."
    )


def format_prompt(ctx: ReportContext) -> str:
    """legacy 단일-문자열 프롬프트 (llama.cpp/Ollama 호환)."""
    return f"{SYSTEM_PROMPT}\n\n{_build_user_payload(ctx)}"


# ═══════════════════════════════════════════════════════
# Output Validation (SIEGE Certification 패턴)
# ═══════════════════════════════════════════════════════


@dataclass
class ValidationResult:
    """LLM 출력 검증 결과."""

    passed: bool
    hallucinated_tickers: list[str]  # 입력에 없는 티커 언급
    warnings: list[str]


#: 종목·약어 토큰 — 한국 종목(`005930.KS`, `0167Z0.KS`)은 접미사까지 한 토큰, 그 외 대문자 2~5자.
#: 앞뒤가 영숫자면 단어 조각이라 잡지 않는다. 점은 막지 않는다 — 한국 종목은 첫 대안이 접미사까지
#: 통째로 먹으므로 `KS` 가 따로 남지 않고, 점을 막으면 `문장.NVDA` 같은 종목을 놓친다 (#1748).
_SYMBOL_RE = re.compile(r"(?<![A-Za-z0-9])([0-9][0-9A-Z]{5}\.K[SQ]|[A-Z]{2,5}(?:\.K[SQ])?)(?![A-Za-z0-9])")


def validate_output(text: str, ctx: ReportContext) -> ValidationResult:
    """LLM 출력을 입력 데이터 대비 검증.

    검증 항목:
    1. 티커 환각: 입력에 없는 티커 언급
    2. 숫자 환각: "승률 XX%", "PF X.X" 등이 입력 데이터와 불일치
    3. 데이터 완성도 경고
    4. 구조 검증: 7단 섹션 구조 준수 여부
    """
    warnings = []
    hallucinated = []

    # ── 1. 티커 환각 검증 ──
    # 종목 표기를 통째로 뽑는다 — 예전 `(?<![A-Za-z])[A-Z]{2,5}` 는 `005930.KS` 의 점 뒤 `KS` 를
    # 따로 잡아 매 실행 환각 경고를 냈다. 입력 [DATA] 에 나온 토큰(지표 약어 `FFR` 등)은 모델이
    # 옮겨 적은 것이지 지어낸 것이 아니므로 허용한다. 입력에 없는 종목만 환각이다.
    # **Test:** tests/llm/test_report.py::TestOutputValidation::test_suffix_and_input_abbreviation_are_not_hallucinations
    mentioned_tickers = set(_SYMBOL_RE.findall(text))
    # 섹션 **내용**에서만 허용 토큰을 만든다 — 고정 섹션 제목("TipRanks, Dataroma, ARK 등")까지 넣으면
    # `ARK` 가 데이터와 무관하게 늘 통과했다 (#1748).
    section_text = "\n".join(
        getattr(ctx, f.name) for f in fields(ReportContext) if f.name.endswith("_section") or f.name == "gate_summary"
    )
    input_tokens = set(_SYMBOL_RE.findall(section_text))
    common_words = {
        "BUY",
        "SELL",
        "HOLD",
        "RSI",
        "MACD",
        "SMA",
        "VIX",
        "ETF",
        "PF",
        "MDD",
        "PE",
        "ROE",
        "CPI",
        "GDP",
        "FOMC",
        "USD",
        "KRW",
        "VOL",
        "OK",
        "ALL",
        "TOP",
        "MAX",
        "MIN",
        "AVG",
        "SPY",
        "THE",
        "AND",
        "FOR",
        "NOT",
        "ARE",
        "BUT",
        "HAS",
        "WAS",
        "BB",
        "EMA",
        "READY",
        "BLOCKED",
        "FAIL",
        "DATA",
        "GATE",
        "PASS",
        "WARN",
        "NOTE",
        "CVaR",
        "VaR",
    }
    hallucinated.extend(sorted(mentioned_tickers - ctx.known_tickers - input_tokens - common_words))
    if hallucinated:
        warnings.append(f"입력 데이터에 없는 티커 언급: {', '.join(hallucinated)}. LLM 환각 가능성.")

    # ── 2. 숫자 환각 검증 ──
    # "승률 XX%" 패턴 추출 후 입력 데이터와 비교
    wr_claims = re.findall(r"승률\s*(\d+)%", text)
    pf_claims = re.findall(r"PF\s*(\d+\.?\d*)", text)
    fabricated_numbers = []

    for wr in wr_claims:
        # 입력에 해당 승률이 존재하는지 확인 (±2% 허용)
        wr_val = int(wr)
        found = False
        for known in ctx.known_numbers:
            try:
                # 입력에서 0.XX 형태의 승률을 100배한 값과 비교
                kv = float(known)
                if abs(kv * 100 - wr_val) <= 2 or abs(kv - wr_val) <= 2:
                    found = True
                    break
            except ValueError:
                continue
        if not found and wr_val not in (0, 100):
            fabricated_numbers.append(f"승률 {wr}%")

    for pf in pf_claims:
        pf_val = float(pf)
        found = any(abs(float(k) - pf_val) < 0.15 for k in ctx.known_numbers if k.replace(".", "").isdigit())
        if not found and pf_val > 0:
            fabricated_numbers.append(f"PF {pf}")

    if fabricated_numbers:
        warnings.append(f"입력 데이터와 불일치하는 수치: {', '.join(fabricated_numbers)}. LLM 숫자 환각 의심.")

    # ── 3. 데이터 완성도 경고 ──
    if ctx.gate_score < 0.5:
        warnings.append(f"데이터 완성도 {ctx.gate_score:.0%}로 낮음. 리포트 신뢰도 제한적.")

    # ── 4. 구조 검증: 7단 섹션 키워드 존재 확인 ──
    required_topics = ["완성도", "시장", "리스크", "시그널", "후보", "전략", "주의"]
    missing_topics = [t for t in required_topics if t not in text]
    if len(missing_topics) >= 4:
        warnings.append(f"리포트 구조 불완전: {', '.join(missing_topics)} 섹션 누락.")

    passed = len(hallucinated) == 0 and len(fabricated_numbers) == 0 and ctx.gate_score >= 0.3
    return ValidationResult(passed=passed, hallucinated_tickers=hallucinated, warnings=warnings)


# ═══════════════════════════════════════════════════════
# Report Generation
# ═══════════════════════════════════════════════════════


def _generate_llamacpp(prompt: str) -> str:
    """llama.cpp로 직접 생성 (GGUF 모델 필요)."""
    if not LLAMA_MODEL_PATH:
        return ""
    try:
        from llama_cpp import Llama  # pyright: ignore[reportMissingImports]  # CI venv 에는 local-llm extra 가 없다

        llm = Llama(model_path=LLAMA_MODEL_PATH, n_ctx=4096, n_gpu_layers=-1, verbose=False)
        # #1890: diskcache 역직렬화 경로를 사용하지 않도록 추론 전에 캐시를 명시적으로 끈다.
        # 선택적 의존성의 advisory 자체가 해결되는 것은 아니다.
        llm.set_cache(None)
        # stream=False (default) returns dict; the overloaded signature can
        # otherwise resolve to Iterator[CreateCompletionStreamResponse] which
        # breaks `output["choices"]` indexing (pylance reportIndexIssue).
        output = llm(prompt, max_tokens=1024, temperature=0.3, stop=["[/DATA]"], stream=False)
        if isinstance(output, dict):
            return output["choices"][0]["text"].strip()
        logger.warning("llama.cpp unexpected response type: %s", type(output).__name__)
        return ""
    except ImportError:
        logger.warning("llama-cpp-python 미설치")
        return ""
    except Exception as e:
        logger.warning(f"llama.cpp 실패: {e}")
        return ""


def _host_is_local(host: str | None) -> bool:
    """`host` URL 의 hostname 이 localhost 계열인지 (STRATEGY §4.4.3).

    포트폴리오 분석 데이터의 외부 egress 방어 — 빈 값/비-localhost 면 False.
    pure predicate (env 미read) — caller 가 host 출처를 결정.
    """
    from urllib.parse import urlparse

    if not host:
        return False
    return urlparse(host).hostname in ("localhost", "127.0.0.1", "::1")


def _generate_ollama(prompt: str) -> str:
    """Ollama HTTP API로 생성. Qwen3.5 thinking 모델 호환."""
    if not OLLAMA_HOST:
        return ""
    # STRATEGY §4.4.3 — Ollama 는 local-only. 비-localhost host (오설정/변조) 면
    # 포트폴리오 분석 prompt 의 외부 egress 를 차단하고 graceful degrade.
    if not _host_is_local(OLLAMA_HOST):
        logger.warning(
            "OLLAMA_HOST '%s' 가 localhost 아님 — STRATEGY §4.4.3 local-only 위반, Ollama 비활성.",
            OLLAMA_HOST,
        )
        return ""
    # 루프백이어도 cloud 모델은 Ollama 서버에서 돈다 (#1969) — 이 기기에 설치된 로컬 모델만 쓴다.
    # 검사와 생성은 별개 요청이라 그 사이 모델 목록이 바뀔 수 있다 — 그 짧은 창은 받아들인다.
    from nuri.llm.local_model_guard import refuse_reason

    reason = refuse_reason(OLLAMA_HOST, OLLAMA_MODEL)
    if reason:
        logger.warning("Ollama 모델 %s 거부 — %s (STRATEGY §4.4.3 local-only)", OLLAMA_MODEL, reason)
        return ""
    import requests as _requests

    from nuri.llm.local_client import load_config

    try:
        num_ctx = int(load_config()["report"]["num_ctx"])
        resp = _requests.post(
            f"{OLLAMA_HOST.rstrip('/')}/api/generate",
            json={
                "model": OLLAMA_MODEL,
                "prompt": prompt,
                "stream": False,
                # 추론을 끈다 — 프롬프트의 `/no_think` 만으로는 qwen3.8 이 추론 텍스트를 먼저 써서
                # num_predict 2000 을 다 쓰고 8개 섹션 중 4개에서 잘렸다(done_reason=length, 2026-10-08).
                # **Test:** tests/llm/test_report.py::TestLLMDeep::test_ollama_request_turns_thinking_off
                "think": False,
                "options": {"temperature": 0.3, "num_predict": 2000, "num_ctx": num_ctx},
            },
            timeout=300,
            # 가드와 같은 경로로 보낸다 (#1969) — requests 는 루프백 요청도 HTTP_PROXY · ALL_PROXY 로 보내므로,
            # 그대로 두면 가드가 확인한 서버와 prompt 가 가는 곳이 달라진다. 키별 None 에 `all` 까지 넣어야 다 빠진다.
            # 스텁은 값을 str 로만 적지만 requests 는 None 을 "이 키 끄기" 로 처리한다(2026-10-27 adapter 실측).
            proxies=cast("dict[str, str]", {"http": None, "https": None, "all": None}),
            allow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
        response = data.get("response", "")

        # Qwen3.5 thinking 모델 처리
        if response.strip():
            for marker in ["## 1.", "# 1. "]:
                idx = response.find(marker)
                if idx > 0:
                    response = response[idx:]
                    break
            response = re.sub(r"\s*\*\s*\*\*", "\n", response)
            response = re.sub(r"\*\*\s*$", "", response, flags=re.MULTILINE)
        elif data.get("thinking"):
            thinking = data["thinking"]
            for marker in ["## 1.", "# 1."]:
                idx = thinking.find(marker)
                if idx >= 0:
                    response = thinking[idx:]
                    break
            if not response:
                response = thinking

        return response
    except _requests.ConnectionError:
        return ""
    except Exception as e:
        # 404 = 모델 미설치 — 스택트레이스보다 고칠 방법을 남긴다. 예외 클래스가 아니라 응답 코드로 본다
        # (requests 모듈째 mock 하는 호출자가 있어 `except HTTPError` 는 TypeError 가 된다).
        if getattr(getattr(e, "response", None), "status_code", None) == 404:
            logger.error(
                "Ollama 에 모델 %s 이 없다 (404) — `ollama pull %s` 하거나 OLLAMA_MODEL 을 설치된 모델로 지정",
                OLLAMA_MODEL,
                OLLAMA_MODEL,
            )
        else:
            logger.exception("Ollama LLM 호출 실패")
        return ""


def _use_strata() -> bool:
    return os.getenv("NURI_ROLE", "").strip().lower() != "production" and os.access(strata.launcher(), os.X_OK)


def _generate_strata(prompt: str) -> str:
    try:
        with strata.server() as session:
            _, _, result = strata.complete(session, prompt, limit=2000, temperature=0.3, timeout=300)
        choice = result["choices"][0]
        if choice.get("finish_reason") == "stop":
            return (choice["message"].get("content") or "").strip()
        logger.warning("Strata 리포트 생성이 완료되지 않음 (%s)", choice.get("finish_reason"))
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        lc.LocalModelError,
        subprocess.SubprocessError,
        requests.RequestException,
    ) as exc:
        logger.warning("Strata 리포트 생성 실패 (%s)", type(exc).__name__)
    return ""


def generate_local_text(prompt: str) -> str:
    if _use_strata():
        text = _generate_strata(prompt)
        if text:
            return text
    return _generate_ollama(prompt)


def generate_llm_report(db_path=None) -> dict:
    """LLM 리포트 생성 (Gate → Context → Generate → Validate).

    Returns:
        dict with keys: report, context, validation, disclaimer, gate_blocked
    """

    ctx = gather_context(db_path)

    # Gate 차단: score < 30%면 리포트 생성 거부
    if ctx.gate_score < 0.3:
        return {
            "report": None,
            "context": ctx.gate_summary,
            "validation": {"passed": False, "warnings": ["데이터 완성도 30% 미만으로 리포트 생성 불가"]},
            "disclaimer": DISCLAIMER,
            "gate_blocked": True,
        }

    prompt = format_prompt(ctx)

    raw_report = ""
    if LLAMA_MODEL_PATH:
        raw_report = _generate_llamacpp(prompt)

    if not raw_report.strip():
        raw_report = generate_local_text(prompt)

    if not raw_report.strip():
        message = (
            "[LLM 생성 실패]\n"
            "로컬 모델이 필요합니다 (포트폴리오 데이터는 외부 LLM 으로 보내지 않습니다):\n"
            "  - LLAMA_MODEL_PATH=모델.gguf  (로컬 llama.cpp)\n"
            "  - Strata Mac 실행기와 등록된 Qwen 모델 확인 (strata status)\n"
            "  - OLLAMA_HOST=http://localhost:11434 + OLLAMA_MODEL=<설치된 모델>  (`ollama list` 로 확인)"
        )

        return {
            "report": None,
            "context": prompt,
            "validation": {"passed": False, "hallucinated_tickers": [], "warnings": [message]},
            "disclaimer": DISCLAIMER,
            "gate_blocked": False,
        }

    # Output Validation
    validation = validate_output(raw_report, ctx)

    # 최종 리포트 조립: 면책 조항 + 검증 결과 + LLM 출력
    final_parts = []

    # 데이터 완성도 경고
    if ctx.gate_score < 0.7:
        final_parts.append(f"📊 데이터 완성도: {ctx.gate_score:.0%} — 일부 지표 미수집")

    # LLM 출력
    final_parts.append(raw_report)

    # 검증 경고
    if validation.warnings:
        final_parts.append("\n---\n⚠️ 검증 경고:")
        for w in validation.warnings:
            final_parts.append(f"  - {w}")

    if validation.hallucinated_tickers:
        final_parts.append(f"  - 환각 의심 티커: {', '.join(validation.hallucinated_tickers)}")

    # 면책 조항 (항상 마지막)
    final_parts.append(f"\n---\n{DISCLAIMER}")

    return {
        "report": "\n".join(final_parts),
        "context": format_prompt(ctx),
        "validation": {
            "passed": validation.passed,
            "hallucinated_tickers": validation.hallucinated_tickers,
            "warnings": validation.warnings,
        },
        "disclaimer": DISCLAIMER,
        "gate_blocked": False,
    }


def generate_llm_report_sync(db_path=None) -> dict:
    """동기 버전 (CLI용). generate_llm_report가 이미 동기이므로 직접 호출."""
    return generate_llm_report(db_path)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: 리포트 생성 + 콘솔 출력 + 파일 저장 (성공 시).

    argv는 현재 사용하지 않으나 testability + PR #593/#595 패턴을 따라 시그니처 유지.
    """
    del argv  # 현재 인자 없음 — 향후 확장 위한 시그니처
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    result = generate_llm_report_sync()

    if result["gate_blocked"]:
        print("❌ Gate 차단: 데이터 부족으로 리포트 생성 불가")
        print(result["context"])
    elif result["report"] is not None:
        print("=== LLM 리포트 ===")
        print(result["report"])

        # 자동 저장
        from pathlib import Path

        report_dir = Path("data/reports") / today_kst()
        report_dir.mkdir(parents=True, exist_ok=True)
        out_path = report_dir / "llm_report.md"
        out_path.write_text(result["report"], encoding="utf-8")
        print(f"\n📄 리포트 저장: {out_path}")

    if result["validation"]["warnings"]:
        print("\n=== 검증 결과 ===")
        for w in result["validation"]["warnings"]:
            print(f"  {w}")

    return 0 if result["gate_blocked"] or result["report"] is not None else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
