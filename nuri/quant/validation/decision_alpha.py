"""Decision-level alpha 판정 도구 — STRATEGY §3.11 사전 고정 기준의 구현 (#831).

3조건 통합 판정 리포트:
  1. mean 30d alpha > 0
  2. ticker-block placebo 순열 p < permutation_p_max (one-sided)
  3. median-decision-date 등분 2분할 모두 mean alpha > 0
+ missing-outcome 비율 공시 (missing_outcome_max_pct 초과 시 판정 무효).

판정 파라미터는 전부 `config/rules.yaml measurement_mode` (사전 고정, lock test
`tests/core/test_rules.py::TestMeasurementMode`) 에서 로드 — 하드코딩 금지.

순열 설계 (ticker_block_placebo, §3.11 표에 사전 고정):
  실 표본의 (ticker → emit 일자 집합) 블록 구조를 유지한 채, 블록의 ticker 만
  동일 시장 (US) eligible universe 에서 치환해 mean alpha null 분포를 생성한다.
  같은 ticker 의 반복 emit 은 null 에서도 같은 치환 ticker 를 공유하므로,
  중첩 관측창·동일일 배치·반복 종목의 의존 구조를 null 이 그대로 상속한다 —
  naive iid 순열은 이 클러스터링을 무시해 anti-conservative (§3.11 근거란).

가격/창 의미론은 ForwardOutcomeTracker 와 동일 (미러 — drift 시 판정 무효):
  entry = close_on_or_before(ticker, emit_date),
  exit  = close_on_or_after(ticker, emit_date + window **calendar days**)
  (forward_outcome_tracker.py `_add_business_days` 는 이름과 달리 calendar-day
  덧셈이고 주말/휴장은 on_or_after 가 흡수 — 동일 규칙 적용).
  단, 실 표본의 observed alpha 는 재계산하지 않고 원장 `decision_outcomes.alpha`
  를 그대로 쓴다 (§3.11: 판정은 원장 쿼리만 인용).

Usage:
    python -m nuri.quant.validation.decision_alpha            # 진행 리포트 (JSON)
    python -m nuri.quant.validation.decision_alpha --seed 828 --n-perm 1000
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import numpy as np

from nuri.core import db
from nuri.core.db import query
from nuri.core.db.execution_ops import RECOMMENDATION_PUBLICATIONS
from nuri.core.rules import RULES
from nuri.core.ticker_names import is_kr_ticker
from nuri.core.timezone import today_kst
from nuri.core.valuation import excess_return, price_return

# 순열 null 오염 방지 — 지수/선물 pseudo-ticker 는 universe 에서 제외.
# (#710 실측: KOSDAQ 이 .KS 필터를 빠져나가 degenerate fold 유발.
#  canonical 목록: config/walkforward_variants.yaml exclude_tickers)
PSEUDO_TICKERS = frozenset({"KOSDAQ", "KOSPI", "GC=F", "TESTAA"})

# 기본 순열 seed — 사전 고정 (reseed-shopping 방지). CLI --seed 로 명시 변경 시
# 리포트에 seed 가 그대로 찍혀 재현 경로가 남는다.
DEFAULT_SEED = 828
PRODUCTION_ROLE = "production"
PRODUCTION_DB = Path(__file__).resolve().parents[3] / "data" / "portfolio.db"


def is_production() -> bool:
    return os.getenv("NURI_ROLE", "").strip().lower() == PRODUCTION_ROLE


def is_production_ledger(db_path: Optional[Path] = None) -> bool:
    return is_production() and Path(os.path.realpath(db_path or db.DB_PATH)) == PRODUCTION_DB


def _criteria() -> dict:
    """rules.yaml measurement_mode 블록 (사전 고정 판정 파라미터)."""
    mm = RULES.get("measurement_mode")
    if not mm:
        raise RuntimeError("config/rules.yaml 에 measurement_mode 블록 없음 (§3.11)")
    return mm


class PriceBook:
    """ticker 별 close 시계열 lazy 캐시 — 순열 1,000회의 가격 조회를 메모리에서.

    tracker 와 동일 SQL 의미론: 진입일 이전(포함) 마지막 close / 청산일 이후(포함) 첫 close.
    """

    def __init__(self, db_path: Optional[Path] = None, *, as_of: Optional[str] = None):
        self._db_path = db_path
        self.as_of = as_of or today_kst()
        self._series: dict[str, tuple[list[str], list[float | None]]] = {}

    def _load(self, ticker: str) -> tuple[list[str], list[float | None]]:
        if ticker not in self._series:
            rows = query(
                "SELECT date, close FROM prices WHERE ticker = ? AND date <= ? AND close IS NOT NULL ORDER BY date",
                (ticker, self.as_of),
                db_path=self._db_path,
                readonly=True,
            )
            dates = [r["date"] for r in rows]
            closes = [
                float(r["close"]) if isinstance(r["close"], (float, int)) and math.isfinite(r["close"]) else None
                for r in rows
            ]
            self._series[ticker] = (dates, closes)
        return self._series[ticker]

    def close(self, ticker: str, date_str: str) -> Optional[float]:
        dates, closes = self._load(ticker)
        i = bisect.bisect_left(dates, date_str)
        if i < len(dates) and dates[i] == date_str:
            return closes[i]
        return None

    def close_on_or_before(self, ticker: str, date_str: str) -> Optional[float]:
        dates, closes = self._load(ticker)
        i = bisect.bisect_right(dates, date_str)
        return closes[i - 1] if i else None

    def close_on_or_after(self, ticker: str, date_str: str) -> Optional[float]:
        dates, closes = self._load(ticker)
        i = bisect.bisect_left(dates, date_str)
        if i < len(dates):
            return closes[i]
        return None


@dataclass
class Sample:
    """판정 표본 (US BUY, primary window, alpha 확정분) + 결측 집계."""

    decisions: list[dict] = field(default_factory=list)  # {decision_id, ticker, emit_date, alpha}
    n_missing_closed: int = 0  # 창이 정산됐는데 alpha 미기록 (결측 편향 공시 대상)
    settled_through: Optional[str] = None  # 벤치마크 마지막 종가일 = 측정 프런티어
    as_of: Optional[str] = None  # 표본을 뜬 기준일 (프런티어 지연 계산용)
    n_ambiguous_publications: int = 0  # 정산된 창에서 원래 BUY의 표본 소속을 복원할 수 없는 추천 ID 수

    @property
    def n(self) -> int:
        return len(self.decisions)

    @property
    def settlement_lag_days(self) -> Optional[int]:
        """기준일과 정산 프런티어의 격차 (일). 둘 중 하나라도 없으면 None.

        정산 기준은 미도착 bar 를 결측으로 세지 않는 대신 **반대 방향으로 거짓말할 수
        있다** — 벤치마크 수집이 통째로 멈추면 프런티어가 얼어붙고, 그 뒤 만기가 온
        결정은 영원히 "아직 미정산"이 되어 결측률이 조용히 낮아진다. 그래서 프런티어
        자체를 리포트에 싣는다 (Surface — 판정을 바꾸지 않고 보이게만 한다).
        """
        if self.settled_through is None or self.as_of is None:
            return None
        return (date.fromisoformat(self.as_of) - date.fromisoformat(self.settled_through)).days

    @property
    def missing_rate_pct(self) -> Optional[float]:
        """결측 비율. **측정 대상이 0 건이면 `None`** — `0.0` 이 아니다.

        `0.0` 은 "결측 없음"으로 읽히는데 실제 상태는 "아직 아무것도 측정되지
        않음"이다. 프로덕션 #brief 가 2026-07-28 · 08-01 두 번 `결측 0.0%/15%` 를
        내보냈고, 그때 n 은 0 이었다 — 사전 등록된 무효화 기준이 통과처럼 보였다.
        """
        total = self.n + self.n_missing_closed
        return (self.n_missing_closed / total * 100.0) if total else None


def _benchmark_settled_through(benchmark: str, as_of: str, db_path: Optional[Path] = None) -> Optional[str]:
    """`as_of` 시점에 원장이 갖고 있는 벤치마크 마지막 종가 날짜 (없으면 None).

    "창이 닫혔다"와 "창이 정산됐다"는 다르다. 만기일이 달력상 지나도 그날의 종가가
    아직 수집되지 않았으면 alpha 는 **계산될 수 없다** — 추적 실패가 아니라 미도착이다.
    `date <= as_of` 로 자르는 이유는 `as_of` 를 과거로 주고 리포트를 재현할 때
    미래 bar 가 정산 판정에 새어 들어가지 않게 하기 위함 (PIT).
    """
    rows = query(
        "SELECT MAX(date) AS d FROM prices WHERE ticker = ? AND close > 0 AND close < ? AND date <= ?",
        (benchmark, math.inf, as_of),
        db_path=db_path,
        readonly=True,
    )
    return dict(rows[0])["d"] if rows else None


def fetch_sample(
    db_path: Optional[Path] = None, as_of: Optional[str] = None, *, criteria: Optional[dict] = None
) -> Sample:
    """§3.11 표본 규약 구현 — declared_date~emit_cutoff 의 US BUY, distinct decision.

    결측 정의: 창 (emit + window calendar days) 이 **정산**됐는데 primary window 의
    alpha 가 원장에 없는 결정 (추적 실패/가격 결측). 정산 = 벤치마크가 만기일 이후의
    종가를 갖고 있는 상태 — `_benchmark_settled_through` 참조.

    표본 모집단은 `recommendations` 다 — emit 기록 자체가 원장이기 때문이다. 예전에는
    `agent_decisions` 와 INNER JOIN 해 미러된 추천만 셌는데, 그 미러를 쓰는 주체가 측정
    대상인 tracker 자신이라 **미러가 밀리면 보고 결측률이 내려가고 실제는 올라간다**
    (게이트가 감시 대상과 반대로 움직인다).

    분자(n)는 이 변경에 영향받지 않는다 — `decision_outcomes.decision_id` 가
    `agent_decisions` 를 FK 로 참조하므로 미러 없는 결정은 alpha 행을 가질 수 없다
    (`db_migrations.py`). 즉 INNER JOIN 이 숨길 수 있었던 행은 전부 결측이었다.
    원래 발행 ID(rec_{id})의 BUY와 당시 출처로 표본을 고정한다. 재발행 판본은
    표본 수를 늘리지 않는다. 최초 소속을 확인할 수 없는 BUY는 별도로 집계한다.

    **모집단은 `source IS NULL` — 합의 파이프라인 산출물만이다** (#1078). 사전등록 시점에
    `recommendations` 를 쓰는 주체는 합의 하나뿐이었고 그 행들은 전부 NULL 이다.
    `buy_candidate_emitter` 는 declared_date(2026-07-08) 한참 뒤에야 영속화를 시작했고,
    넣으면 사전등록된 모집단이 측정 도중 205건에서 배 가까이 불어난다. 제외는 모집단을
    사전등록 시점 그대로 유지하는 선택이며 사용자 결정(2026-08-18)이다.

    ⚠️ **긍정 조건(`IS NULL`)이지 부정 조건(`!= 'emitter'`)이 아니다.** 후자로 쓰면 앞으로
    추가되는 **모든** 새 writer 가 라벨만 다르면 표본에 조용히 들어온다 — 사전등록된
    모집단이 코드 변경 없이 넓어지는 경로다 (Codex P1). 새 writer 를 표본에 넣으려면
    여기를 명시적으로 고쳐야 하고, 그건 STRATEGY 기록이 따르는 사전등록 개정이다.
    """
    mm = criteria if criteria is not None else _criteria()
    window = int(mm["primary_window_days"])
    today = as_of or today_kst()
    settled_through = _benchmark_settled_through(str(mm["benchmark"]), today, db_path=db_path)

    rows = query(
        f"""
        SELECT r.id, r.revision, r.decision_id, r.ticker, r.date AS emit_date, r.source_known,
               o.alpha, o.realized_return, o.benchmark_return, o.benchmark_ticker
        FROM ({RECOMMENDATION_PUBLICATIONS}) r
        LEFT JOIN agent_decisions d ON d.decision_id = r.decision_id AND d.action = r.action
                                   AND d.ticker = r.ticker AND d.as_of_date = r.date AND d.status IN ('emitted','superseded')
        LEFT JOIN decision_outcomes o
               ON o.decision_id = d.decision_id AND o.observation_window = ?
              AND o.tracked_as_of_date BETWEEN date(r.date, ?) AND ?
        WHERE r.action = 'BUY'
          AND r.source IS NULL
          AND r.date >= ? AND r.date <= ?
        ORDER BY r.date, r.id
        """,
        (window, f"+{window} days", today, mm["declared_date"], min(today, mm["emit_cutoff_date"])),
        db_path=db_path,
        readonly=True,
    )

    sample = Sample(settled_through=settled_through, as_of=today)
    original_buys = set()
    unresolved = set()
    for raw in rows:
        r = dict(raw)
        # §3.11 판정은 US-only 고정 — KR(.KS + .KQ) 은 별도 사전등록 전까지 진단 전용.
        # SQL `NOT LIKE '%.KS'` 는 .KQ 를 통과시켰다 (#925). 판별은 canonical helper 로만.
        if is_kr_ticker(r["ticker"]):
            continue
        target = (date.fromisoformat(r["emit_date"]) + timedelta(days=window)).isoformat()
        settled = settled_through is not None and target <= settled_through
        if r["revision"] != 1 or not r["source_known"]:
            if settled:
                unresolved.add(r["id"])
            continue
        original_buys.add(r["id"])
        alpha = r["alpha"]
        observed = excess_return(r["realized_return"], r["benchmark_return"])
        if r["benchmark_ticker"] == mm["benchmark"] and observed is not None and alpha == observed:
            sample.decisions.append(
                {
                    "decision_id": r["decision_id"],
                    "ticker": r["ticker"],
                    "emit_date": r["emit_date"],
                    "alpha": float(alpha),
                }
            )
            continue
        # 창이 정산됐는데 미기록 → 결측 (미도래분·미정산분은 결측 아님)
        if settled:
            sample.n_missing_closed += 1
    sample.n_ambiguous_publications = len(unresolved - original_buys)
    return sample


def sample_membership(rec: Optional[dict]) -> dict:
    """추천 한 건의 §3.11 표본 소속 — 결정 상세 화면의 배지 (#1909).

    `fetch_sample` 과 같은 규칙이다: SQL 의 `action = 'BUY'` · `source IS NULL` · 기간 조건과
    Python 의 KR 제외를 옮겼다. 어긋나면 화면이 판정과 다른 표본을 말하므로
    `TestSampleMembershipMatchesFetchSample` 이 같은 모집단에서 둘을 대조한다.
    추천이 없는 결정(합의가 emit 하지 않은 것)은 측정 대상이 아니다.
    """
    if rec is None:
        return {"sample": "untracked", "reasons": ["no recommendation emitted for this decision"]}
    if rec["action"] == "UNKNOWN":
        return {"sample": "untracked", "reasons": ["consensus unavailable"]}
    mm = _criteria()
    reasons = []
    if rec.get("revision", 1) != 1:
        reasons.append("reissued recommendation (original decision ID only)")
    if rec["action"] != "BUY":
        reasons.append(f"action {rec['action']} (BUY only)")
    if rec.get("source") is not None:
        reasons.append(f"source {rec['source']} (consensus rows only)")
    if rec["date"] < mm["declared_date"]:
        reasons.append("emitted before declared_date")
    if rec["date"] > mm["emit_cutoff_date"]:
        reasons.append("emitted after emit_cutoff_date")
    if is_kr_ticker(rec["ticker"]):
        reasons.append("KR ticker (US-only adjudication)")
    return {"sample": "diagnostic" if reasons else "judgment", "reasons": reasons}


def _blocks(decisions: list[dict]) -> dict[str, list[str]]:
    """ticker → emit 일자 리스트 (실 표본의 반복 구조)."""
    blocks: dict[str, list[str]] = {}
    for d in decisions:
        blocks.setdefault(d["ticker"], []).append(d["emit_date"])
    return blocks


def _placebo_alpha(book: PriceBook, ticker: str, emit_date: str, window: int, benchmark: str) -> Optional[float]:
    """치환 ticker 의 (emit, window) alpha — tracker 공식 미러 (BUY 전용)."""
    entry = book.close_on_or_before(ticker, emit_date)
    target = (date.fromisoformat(emit_date) + timedelta(days=window)).isoformat()
    exit_p = book.close_on_or_after(ticker, target)
    b_entry = book.close_on_or_before(benchmark, emit_date)
    b_exit = book.close_on_or_after(benchmark, target)
    return excess_return(price_return(entry, exit_p), price_return(b_entry, b_exit))


def _eligible_substitutes(
    book: PriceBook,
    blocks: dict[str, list[str]],
    window: int,
    benchmark: str,
    db_path: Optional[Path] = None,
) -> dict[str, list[str]]:
    """블록별 치환 후보 — 해당 블록의 모든 emit 일자에서 placebo alpha 계산 가능한
    US ticker (원 ticker·benchmark·pseudo 제외). 결정론 보장 위해 정렬 유지."""
    rows = query(
        "SELECT DISTINCT ticker FROM prices WHERE date <= ? ORDER BY ticker",
        (book.as_of,),
        db_path=db_path,
        readonly=True,
    )
    universe = [dict(r)["ticker"] for r in rows]
    # 치환 universe 도 표본과 같은 시장이어야 null 이 유효 — KR(.KS + .KQ) 제외 (#925).
    universe = [t for t in universe if not is_kr_ticker(t) and t not in PSEUDO_TICKERS and t != benchmark]

    eligible: dict[str, list[str]] = {}
    for ticker, dates in blocks.items():
        cands = []
        for t in universe:
            if t == ticker:
                continue
            if all(_placebo_alpha(book, t, d, window, benchmark) is not None for d in dates):
                cands.append(t)
        eligible[ticker] = cands
    return eligible


@dataclass
class PermutationResult:
    p_value: float
    n_permutations: int
    observed_mean: float
    null_means: list[float]
    seed: int
    skipped_blocks: list[str]  # 치환 후보 없어 null 에서 실측 alpha 유지된 블록 (공시)


def ticker_block_placebo(
    sample: Sample,
    n_perm: int,
    seed: int,
    db_path: Optional[Path] = None,
    *,
    criteria: Optional[dict] = None,
) -> PermutationResult:
    """§3.11 사전 고정 순열 — one-sided p = (1 + #{null ≥ obs}) / (N + 1)."""
    mm = criteria if criteria is not None else _criteria()
    window = int(mm["primary_window_days"])
    benchmark = str(mm["benchmark"])

    observed = math.fsum(d["alpha"] for d in sample.decisions) / sample.n
    blocks = _blocks(sample.decisions)
    book = PriceBook(db_path=db_path, as_of=sample.as_of)
    eligible = _eligible_substitutes(book, blocks, window, benchmark, db_path=db_path)
    skipped = sorted([t for t, c in eligible.items() if not c])

    rng = np.random.default_rng(seed)
    tickers = sorted(blocks.keys())  # 결정론 — dict 순회 아닌 정렬 순서
    null_means: list[float] = []
    fixed_alphas = [d["alpha"] for d in sample.decisions if not eligible[d["ticker"]]]
    for _ in range(n_perm):
        alphas = fixed_alphas.copy()
        for t in tickers:
            dates = blocks[t]
            cands = eligible[t]
            if not cands:
                continue
            sub = cands[int(rng.integers(len(cands)))]
            for dt in dates:
                a = _placebo_alpha(book, sub, dt, window, benchmark)
                if a is None:
                    # `_eligible_substitutes` 가 블록의 **모든** 날짜에서 해소되는
                    # ticker 만 남기므로 도달 불가. 건너뛰면 count 만 줄어 null 평균이
                    # 조용히 편향되므로, 계약이 깨지면 조용히 가지 말고 터뜨린다.
                    raise RuntimeError(f"placebo alpha 미해소: {sub} @ {dt} — eligible 계약 위반")
                alphas.append(a)
        null_means.append(math.fsum(alphas) / sample.n)

    ge = sum(1 for m in null_means if m >= observed)
    p = (1 + ge) / (n_perm + 1)
    return PermutationResult(
        p_value=p,
        n_permutations=n_perm,
        observed_mean=observed,
        null_means=null_means,
        seed=seed,
        skipped_blocks=skipped,
    )


def median_split_means(sample: Sample) -> dict:
    """median-decision-date 등분 2분할 (n 균형 보장 — §3.11)."""
    ordered = sorted(sample.decisions, key=lambda d: (d["emit_date"], d["decision_id"]))
    half = len(ordered) // 2
    h1, h2 = ordered[:half], ordered[half:]
    return {
        "h1_n": len(h1),
        "h1_mean": float(np.mean([d["alpha"] for d in h1])) if h1 else None,
        "h2_n": len(h2),
        "h2_mean": float(np.mean([d["alpha"] for d in h2])) if h2 else None,
    }


def adjudicate(
    db_path: Optional[Path] = None,
    n_perm: Optional[int] = None,
    seed: int = DEFAULT_SEED,
    as_of: Optional[str] = None,
) -> dict:
    """3조건 통합 판정 리포트 (JSON-직렬화 가능 dict).

    운영 원장·등록 설정의 기본 실행만 공식 판정을 낸다. 재생 및 설정 변경은 DIAGNOSTIC이다.
    """
    mm = _criteria()
    live_day = today_kst()
    evaluation_date = str(mm["evaluation_date"])
    cutoff = as_of or min(live_day, evaluation_date)
    permutations = int(n_perm if n_perm is not None else mm["permutation_n"])
    official_inputs = (
        is_production_ledger(db_path=db_path)
        and as_of is None
        and permutations == int(mm["permutation_n"])
        and seed == DEFAULT_SEED
    )
    pre_evaluation = min(live_day, cutoff) < evaluation_date
    if official_inputs and not pre_evaluation:
        from nuri.quant.validation.alpha_archive import _official_report

        return _official_report(db_path=PRODUCTION_DB, criteria=mm, seed=seed)
    report = _measure(db_path, mm, cutoff, permutations, seed)
    report.update(pre_evaluation=pre_evaluation, report_scope="production" if official_inputs else "diagnostic")
    if not official_inputs:
        report["verdict"] = "DIAGNOSTIC"
    elif pre_evaluation and report["verdict"] not in {"INVALID_STALE_BENCHMARK", "NO_SAMPLE"}:
        report["verdict"] = "PROGRESS_REPORT"
    return report


def _measure(db_path: Optional[Path], mm: dict, cutoff: str, permutations: int, seed: int) -> dict:
    sample = fetch_sample(db_path=db_path, as_of=cutoff, criteria=mm)
    report = _evaluate_sample(sample, mm, permutations, seed, db_path=db_path)
    verdict = report["verdict"]
    if sample.n_ambiguous_publications:
        verdict = "NOT_MEASURABLE"
        report["reason"] = (
            f"정산된 후보 {sample.n_ambiguous_publications}건의 최초 US BUY 발행 ID와 출처를 확인할 수 없어 판정을 보류한다."
        )
    report.update(
        as_of=cutoff,
        evaluation_date=str(mm["evaluation_date"]),
        n_ambiguous_publications=sample.n_ambiguous_publications,
        criteria_verdict_if_final=verdict,
        verdict=verdict,
    )
    return report


def _evaluate_sample(sample: Sample, mm: dict, n_perm: int, seed: int, db_path: Optional[Path]) -> dict:
    missing_pct = sample.missing_rate_pct
    report: dict = {
        "data_basis": "지정 원장의 발행일·만기·측정일·거래일 기준. 당시 데이터 판본의 재현에는 당시 스냅샷이 필요하다.",
        "criteria_source": "config/rules.yaml measurement_mode (§3.11 사전 고정)",
        "window_days": int(mm["primary_window_days"]),
        "benchmark": mm["benchmark"],
        "n": sample.n,
        "n_missing_closed": sample.n_missing_closed,
        "min_n_required": int(mm["min_n_us_buy_decisions"]),
        "missing_rate_pct": None if missing_pct is None else round(missing_pct, 1),
        # 측정 프런티어 — 결측률이 "정산된 것만" 세므로, 프런티어가 멈추면 결측률이
        # 조용히 낮아진다. 판정을 바꾸진 않지만 그 상태를 리포트에서 볼 수 있어야 한다.
        "settled_through": sample.settled_through,
        "settlement_lag_days": sample.settlement_lag_days,
        "max_settlement_lag_days": int(mm["max_settlement_lag_days"]),
        "missing_max_pct": int(mm["missing_outcome_max_pct"]),
    }

    # 정산 정지는 **표본 유무보다 앞**이다. 뒤에 두면 벤치마크가 얼어 확정 alpha 가 하나도
    # 없을 때 `NO_SAMPLE` 로 빠져나가는데, 그건 "아직 쌓이는 중"으로 읽힌다 — 실제로는
    # 측정이 멈춘 것이다. 프로덕션이 지금 대부분의 시간을 보내는 상태가 정확히 n=0 이라
    # (2026-07-28 · 08-01 브리핑) 이 순서가 뒤집혀 있으면 피드가 죽어도 아무도 모른다.
    lag = sample.settlement_lag_days
    max_lag = int(mm["max_settlement_lag_days"])
    stale_benchmark = lag is None or lag > max_lag
    if stale_benchmark:
        report.update(
            {
                "verdict": "INVALID_STALE_BENCHMARK",
                # `None` 을 문자열에 그대로 흘리면 브리핑에 "프런티어 None" 이 찍힌다.
                # 종가가 아예 없는 상태와 뒤처진 상태는 문장 자체를 나눈다.
                "reason": (
                    f"벤치마크({mm['benchmark']}) 종가가 원장에 없다 — 측정 불가"
                    if lag is None
                    else (
                        f"벤치마크 정산 프런티어 {sample.settled_through} — "
                        f"기준일 {sample.as_of} 대비 {lag}일 뒤처짐 (한도 {max_lag}일). 측정 중단."
                    )
                ),
            }
        )
        return report

    if sample.n == 0:
        if missing_pct is not None and missing_pct > float(mm["missing_outcome_max_pct"]):
            report.update(
                verdict="INVALID_MISSING",
                reason=f"정산된 {sample.n_missing_closed}건 전체의 초과수익이 결측",
            )
        else:
            report.update(verdict="NO_SAMPLE", reason="정산된 평가 표본 없음")
        return report

    perm = ticker_block_placebo(sample, n_perm=n_perm, seed=seed, db_path=db_path, criteria=mm)
    halves = median_split_means(sample)
    cond = {
        "mean_alpha_positive": perm.observed_mean > 0,
        "permutation_significant": perm.p_value < float(mm["permutation_p_max"]),
        "both_halves_positive": bool(
            halves["h1_mean"] is not None
            and halves["h2_mean"] is not None
            and halves["h1_mean"] > 0
            and halves["h2_mean"] > 0
        ),
    }
    report.update(
        {
            "mean_alpha": round(perm.observed_mean, 6),
            "p_value": round(perm.p_value, 6),
            "p_max": float(mm["permutation_p_max"]),
            "permutation": {
                "scheme": mm["permutation_scheme"],
                "n": perm.n_permutations,
                "seed": perm.seed,
                "one_sided": True,
                "skipped_blocks": perm.skipped_blocks,
            },
            "halves": halves,
            "conditions": cond,
        }
    )

    # 판정 우선순위: (정산 정지 무효 — 위에서 이미 return) > 결측 무효 > 표본 미달 > 3조건
    #
    # 정산 정지가 여기 없는 이유: 결측률은 **정산된 창만** 세므로 벤치마크 수집이 멈추면
    # 미해소 결정이 결측에서 빠져나가 결측률이 조용히 **내려간다** — 측정이 망가질수록
    # 결측 게이트가 깨끗해 보인다. 그래서 그 검사는 표본 유무보다도 앞에 둔다.
    # `None` = 측정 대상 0 건 → 무효화할 판정이 없다 (위 NO_SAMPLE 조기 return 이
    # 이미 걸러내므로 여기선 항상 실수지만, 비교 전에 의미를 명시한다).
    if missing_pct is not None and missing_pct > float(mm["missing_outcome_max_pct"]):
        verdict = "INVALID_MISSING"  # 판정 무효 — 측정 연장 (§3.11 오염 방지 행)
    elif sample.n < int(mm["min_n_us_buy_decisions"]):
        verdict = "INSUFFICIENT_N"
    elif all(cond.values()):
        verdict = "CRITERIA_MET"
    else:
        verdict = "CRITERIA_NOT_MET"
    report["verdict"] = verdict
    return report


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="§3.11 decision-level alpha 판정 리포트 (#831)")
    parser.add_argument("--db", type=Path, default=None, help="DB 경로 (기본: production 원장 규약 — §3.11)")
    parser.add_argument("--as-of", type=date.fromisoformat, help="포함할 마지막 날짜 (YYYY-MM-DD, 기본: KST 오늘)")
    parser.add_argument("--n-perm", type=int, default=None, help="순열 수 override (기본: config permutation_n)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"순열 seed (기본 {DEFAULT_SEED}, 사전 고정)")
    args = parser.parse_args(argv)

    report = adjudicate(
        db_path=args.db, n_perm=args.n_perm, seed=args.seed, as_of=args.as_of.isoformat() if args.as_of else None
    )
    report.pop("null_means", None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
