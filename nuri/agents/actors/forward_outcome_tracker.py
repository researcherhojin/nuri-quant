"""ForwardOutcomeTracker — Layer B actor (#529 Phase 2 closed-loop — canonical #11).

DecisionCompiler #8 가 emit 한 decision 의 *실제 결과* 추적 → HypothesisRegistry #4
의 hypothesis 자동 validate (성공) / reject (실패). Phase 2 의 closed-loop 완성.

Layer B 설계 (Codex Round 5):
- ZERO LLM, deterministic 측정
- Lookahead bias 차단: as_of_date + observation_window 이후 데이터만 사용
- 미래 가격 데이터 없으면 insufficient_data (false validation 차단)

Validation rule (defaults):
- Window 7d:  realized_return >= +5% → pass / <= -5% → reject / 사이 → insufficient
- Window 14d: realized_return >= +7% → pass / <= -7% → reject
- Window 30d: realized_return >= +10% → pass / <= -10% → reject
- Threshold 도달 (hit_threshold=True) 시 항상 pass
- HOLD action 의 decision 은 추적 X (BUY/SELL 만)

Anti-pattern 방지 (lock-test):
- as_of_date + window > today → insufficient (lookahead 위반 시도 차단)
- agent_decisions 에 ticker price 없음 → insufficient_data
- hypothesis 가 이미 validated/rejected/expired → update X (status machine 위반 차단)
- HOLD decision 추적 시도 → skip (의미 없음)

Discord publish:
- hypothesis 자동 validation (pass/reject) → ROLLOUT 채널
- best-effort: publish 실패해도 actor outcome 영향 X
"""

from __future__ import annotations

import json
import logging
import math
from itertools import islice
from typing import Any, Optional

from nuri.agents.base import REGISTRY, Actor, ActorResult, Layer, Outcome, RunContext
from nuri.core.asset_class import classify_asset_class
from nuri.core.db import (
    backfill_agent_decisions_from_recommendations,
    log_decision_outcome,
    query,
    reject_hypothesis,
    settle_pending_benchmarks,
    validate_hypothesis,
)
from nuri.core.db.execution_ops import RECOMMENDATION_PUBLICATIONS
from nuri.core.rules import OUTCOME_WINDOW_THRESHOLDS, RULES
from nuri.core.ticker_names import is_kr_ticker
from nuri.core.timezone import today_kst
from nuri.core.valuation import excess_return, price_return

logger = logging.getLogger(__name__)

# ─── window 별 validation 임계값 — `config/rules.yaml outcome_tracking` ─────────
# 이름을 유지해 기존 import/테스트가 그대로 돈다. **복사본**을 들고 있는다 —
# 별칭으로 두면 테스트의 `patch.dict` 가 `nuri.core.rules` 의 원본을 제자리에서
# 바꿔 다른 모듈까지 오염된다.
WINDOW_THRESHOLDS: dict[int, tuple[float, float]] = dict(OUTCOME_WINDOW_THRESHOLDS)
# ⚠️ config 로 옮기지 말 것. 이 튜플이 window 키 집합을 `decision_outcomes` CHECK
# 제약(7/14/30)에 붙들어 매는 유일한 장치다 — config 로 가면 YAML 한 줄로
# §3.11 사전등록 window 30 을 조용히 끌 수 있게 된다.
SUPPORTED_WINDOWS: tuple[int, ...] = (7, 14, 30)
DEFAULT_BENCHMARK_TICKER = "SPY"  # 시장 베타 — alpha 산출 baseline (US, §3.11 사전등록 판정 기준)


def benchmark_for(ticker: str, sector: str = "") -> Optional[str]:
    """결정의 **기초자산**이 속한 시장의 벤치마크 (#833 → #1459). None = 적합한 벤치마크 없음.

    KR 결정을 SPY 로 재면 alpha 에 환율 + 시장 스타일 차이가 통째로 섞인다 —
    KOSPI 가 -3%, SPY 가 +1% 인 날 KR 종목의 -2% 는 SPY 기준 -3% alpha 지만
    실제로는 시장 대비 +1% 다. 부호까지 뒤집히므로 KR 표본은 SPY 기준으로는
    해석 불가다. **같은 논리가 KRX 상장 US 추종 ETF 에는 반대로 적용된다**: 기초가
    S&P500 인데 KOSPI 를 빼면 바로 그 FX + 스타일 차이를 도입한다. #833 은 상장
    시장(.KS)으로 골랐고, 원장 실측(2026-09-08, mini) KOSPI 행 1,200 중 525 가
    비-한국 기초자산이었다 — US 지수 ETF 의 30d "alpha" 가 −15%p 로, 그 창의
    KOSPI−S&P 스프레드였다. 그래서 상장 시장이 아니라 `asset_class_rules`
    (분류 정본 하나)로 고른다.

    두 경계를 지킨다.
    - **US 상장 결정은 map 을 보지 않는다** — §3.11 판정 표본이고 벤치마크는 SPY 로
      사전등록됐다. US 상장 원자재·채권 ETF 를 여기서 "벤치마크 없음" 으로 바꾸면 판정
      표본의 결측이 움직인다 — 그건 사후 개정이라 STRATEGY PR 대상이다.
    - **채권·원자재는 None** — 어떤 주식 지수도 맞지 않는다. 대체 지수를 고르는 대신
      alpha 를 내지 않는다. tracker 는 벤치마크 가격 부재를 이미 alpha NULL 로 다루므로
      새 상태가 아니고, `benchmark_ticker` NULL 이 "설계상 없음" 을 자기기술한다
      (가격 결측은 시도한 티커가 남고 `benchmark_return` 만 NULL 이라 구분된다).

    map 이 없거나 자산군이 미등재면 US 기준으로 폴백한다 — 조용히 틀린 값을 쓰는 게
    아니라, 어느 쪽을 썼는지는 매 outcome row 의 `benchmark_ticker` 에 기록된다.
    """
    mm = RULES.get("measurement_mode") or {}
    if not is_kr_ticker(ticker):
        return str(mm.get("benchmark") or DEFAULT_BENCHMARK_TICKER)

    # 분류 정본은 `nuri/core/asset_class.py` 하나 — 사본을 두면 두 분류가 갈라진다.
    rules = RULES.get("asset_class_rules") or []
    asset_class = classify_asset_class(ticker, sector or "", rules)
    by_class = mm.get("benchmark_by_asset_class") or {}
    if asset_class not in by_class:
        return DEFAULT_BENCHMARK_TICKER
    value = by_class[asset_class]
    return str(value) if value else None


@REGISTRY.register
class ForwardOutcomeTracker(Actor):
    """Closed-loop outcome tracker — emit → measure → validate.

    Actions (input_data['action']):
        scan       — 추적 가능한 emitted decision 들을 일괄 측정 (cron-style)
        track_one  — 단일 decision_id 측정
        last_outcome — decision_id 의 가장 최근 outcome 조회 (read-only)

    Outcome 매핑 (Layer B):
        PASS — 측정 + validation 성공
        WARN — insufficient_data (가격 부족 또는 lookahead) / HOLD skip
        BLOCK — invalid input
    """

    name = "forward-outcome-tracker"
    version = "0.1.0"
    layer = Layer.B

    VALID_ACTIONS: tuple[str, ...] = ("scan", "track_one", "last_outcome")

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
        if action == "track_one":
            return self._track_one(input_data, ctx)
        return self._last_outcome(input_data)

    # ─── handlers ─────────────────────────────────────────────

    def _scan(self, input_data: dict[str, Any], ctx: RunContext) -> ActorResult:
        """Emitted decisions 를 cron-style 으로 일괄 측정.

        windows: 측정할 observation window list (default: 모든 supported)
        max_decisions: 한 번에 처리할 최대 개수 (default 100). 만기 §3.11 표본의 별도 보충 배치도 같은 상한을 쓴다.
        """
        windows = input_data.get("windows") or list(SUPPORTED_WINDOWS)
        for w in windows:
            if w not in SUPPORTED_WINDOWS:
                return ActorResult(
                    output={"error": f"unsupported window {w}, allowed {SUPPORTED_WINDOWS}"},
                    outcome=Outcome.BLOCK,
                    input_summary=f"scan windows={windows}",
                )
        max_decisions = int(input_data.get("max_decisions", 100))

        # recommendations -> agent_decisions ledger 동기화 (FK 충족 + 측정 대상 확보).
        synced = backfill_agent_decisions_from_recommendations()

        rows = query(
            """SELECT decision_id, ticker, as_of_date, action, inputs_json
               FROM agent_decisions
               WHERE status = 'emitted' AND action IN ('BUY','SELL')
               ORDER BY created_at DESC LIMIT ?""",
            (max_decisions,),
        )

        mm = RULES["measurement_mode"]
        primary_window = int(mm["primary_window_days"])
        work = [(row, windows) for row in rows]
        if primary_window in windows:
            # 최근 N개 밖으로 밀렸거나 재발행한 원 결정을 원래 ID로 측정한다.
            due = query(
                f"""SELECT d.decision_id, d.ticker, d.as_of_date, d.action, d.inputs_json
                    FROM ({RECOMMENDATION_PUBLICATIONS}) r JOIN agent_decisions d
                      ON d.decision_id=r.decision_id AND d.ticker=r.ticker AND d.as_of_date=r.date AND d.action=r.action
                    LEFT JOIN decision_outcomes o ON o.decision_id=d.decision_id AND o.observation_window=?
                    WHERE r.revision=1 AND r.source_known AND r.source IS NULL AND r.action='BUY'
                      AND d.status IN ('superseded','emitted') AND r.date BETWEEN ? AND ?
                      AND date(r.date, ?) <= ? AND o.realized_return IS NULL
                      AND (o.decision_id IS NULL OR o.hypothesis_validation='insufficient_data')
                    ORDER BY o.tracked_as_of_date, r.date, r.id""",
                (primary_window, mm["declared_date"], mm["emit_cutoff_date"], f"+{primary_window} days", today_kst()),
            )
            recent = {row["decision_id"] for row in rows}
            backlog = (row for row in due if row["decision_id"] not in recent and not is_kr_ticker(row["ticker"]))
            work.extend(
                (row, [primary_window]) for row in islice(backlog, max_decisions if max_decisions >= 0 else None)
            )

        # 지연 벤치마크는 최신 decision 목록 밖으로 밀린 행도 원래 종목 수익률로 정산한다.
        recovered = settle_pending_benchmarks(windows, today_kst(), max_decisions, ctx.run_id)
        recovered_keys = {(r["decision_id"], r["window"]) for r in recovered}
        finalized_rows = query(
            """SELECT decision_id, observation_window
               FROM decision_outcomes
               WHERE hypothesis_validation IN ('pass', 'reject')
                  OR realized_return IS NOT NULL"""
        )
        finalized = {(r["decision_id"], int(r["observation_window"])) for r in finalized_rows}

        results: list[dict[str, Any]] = recovered
        skipped_finalized = 0
        for row, due_windows in work:
            r = dict(row)
            for window in due_windows:
                if (r["decision_id"], window) in finalized:
                    skipped_finalized += (r["decision_id"], window) not in recovered_keys
                    continue
                outcome = self._measure_one(
                    decision_id=r["decision_id"],
                    ticker=r["ticker"],
                    as_of_date=r["as_of_date"],
                    action=r["action"],
                    inputs_json=r["inputs_json"],
                    window=window,
                    ctx=ctx,
                )
                results.append(outcome)

        n_pass = sum(1 for o in results if o["validation"] == "pass")
        n_reject = sum(1 for o in results if o["validation"] == "reject")
        n_insuf = sum(1 for o in results if o["validation"] == "insufficient_data")

        return ActorResult(
            output={
                "synced_from_recommendations": synced,
                "scanned": len(work),
                "windows": windows,
                "n_measurements": len(results),
                "n_benchmarks_completed": len(recovered_keys),
                "skipped_finalized": skipped_finalized,
                "n_pass": n_pass,
                "n_reject": n_reject,
                "n_insufficient": n_insuf,
                "results": results[:50],  # truncate for audit_ledger
            },
            outcome=Outcome.PASS,
            sample_n=len(results),
            input_summary=f"scan {len(work)} dec, {len(windows)} selected windows → {n_pass}p/{n_reject}r/{n_insuf}i",
        )

    def _track_one(self, input_data: dict[str, Any], ctx: RunContext) -> ActorResult:
        decision_id = input_data.get("decision_id")
        window = input_data.get("observation_window", 7)
        if not decision_id:
            return ActorResult(
                output={"error": "track_one requires 'decision_id'"},
                outcome=Outcome.BLOCK,
                input_summary="track_one",
            )
        if window not in SUPPORTED_WINDOWS:
            return ActorResult(
                output={"error": f"observation_window must be {SUPPORTED_WINDOWS}, got {window}"},
                outcome=Outcome.BLOCK,
                input_summary=f"track_one {decision_id}",
            )

        rows = query(
            "SELECT decision_id, ticker, as_of_date, action, inputs_json FROM agent_decisions WHERE decision_id = ?",
            (decision_id,),
        )
        if not rows:
            return ActorResult(
                output={"error": f"decision_id {decision_id!r} not found"},
                outcome=Outcome.BLOCK,
                input_summary=f"track_one {decision_id}",
            )
        r = dict(rows[0])
        if r["action"] == "HOLD":
            return ActorResult(
                output={"decision_id": decision_id, "skipped": "HOLD action — no tracking"},
                outcome=Outcome.WARN,
                input_summary=f"track_one {decision_id} HOLD skip",
            )

        settle_pending_benchmarks([window], today_kst(), 1, ctx.run_id, decision_id=decision_id)
        measured = query(
            """SELECT hypothesis_validation AS validation, realized_return, alpha, hit_threshold FROM decision_outcomes
               WHERE decision_id=? AND observation_window=?
                 AND (realized_return IS NOT NULL OR hypothesis_validation IN ('pass','reject'))""",
            (decision_id, window),
        )
        if measured:
            result = dict(
                measured[0],
                decision_id=decision_id,
                window=window,
                ticker=r["ticker"],
                hit_threshold=bool(measured[0]["hit_threshold"]),
                hypothesis_id=self._extract_hypothesis_id(r["inputs_json"]),
            )
        else:
            result = self._measure_one(
                decision_id=r["decision_id"],
                ticker=r["ticker"],
                as_of_date=r["as_of_date"],
                action=r["action"],
                inputs_json=r["inputs_json"],
                window=window,
                ctx=ctx,
            )
        outcome = Outcome.PASS if result["validation"] in ("pass", "reject") else Outcome.WARN
        return ActorResult(
            output=result,
            outcome=outcome,
            sample_n=1,
            input_summary=f"track_one {decision_id} w{window} {result['validation']}",
        )

    @staticmethod
    def _last_outcome(input_data: dict[str, Any]) -> ActorResult:
        decision_id = input_data.get("decision_id")
        if decision_id:
            rows = query(
                """SELECT * FROM decision_outcomes WHERE decision_id = ?
                   ORDER BY observation_window DESC LIMIT 1""",
                (decision_id,),
            )
        else:
            rows = query("SELECT * FROM decision_outcomes ORDER BY created_at DESC, rowid DESC LIMIT 1")
        if not rows:
            return ActorResult(
                output={"error": "no decision_outcomes row found"},
                outcome=Outcome.WARN,
                input_summary="last_outcome",
            )
        r = dict(rows[0])
        return ActorResult(
            output=r,
            outcome=Outcome.PASS,
            input_summary=f"last_outcome {r['decision_id']} w{r['observation_window']}",
        )

    # ─── core measurement ─────────────────────────────────────

    def _measure_one(
        self,
        decision_id: str,
        ticker: str,
        as_of_date: str,
        action: str,
        inputs_json: str,
        window: int,
        ctx: RunContext,
    ) -> dict[str, Any]:
        """단일 (decision, window) 측정 → outcome row + 자동 validation trigger.

        Returns dict with: decision_id, window, validation, realized_return, alpha, ...
        """
        today = today_kst()
        from datetime import date

        as_of = date.fromisoformat(as_of_date)
        target_date = self._add_business_days(as_of, window).isoformat()

        # ─── lookahead guard: target_date 가 미래면 insufficient ───
        if target_date > today:
            log_decision_outcome(
                decision_id=decision_id,
                observation_window=window,
                tracked_as_of_date=today,
                hypothesis_validation="insufficient_data",
                notes=f"target_date {target_date} > today {today} (lookahead guard)",
                run_id=ctx.run_id,
                preserve_measured=True,
            )
            return {
                "decision_id": decision_id,
                "window": window,
                "validation": "insufficient_data",
                "reason": "lookahead — target_date in future",
            }

        # ─── 가격 조회 ───
        entry = self._fetch_close_on_or_before(ticker, as_of_date)
        exit_p = self._fetch_close_on_or_after(ticker, target_date, today)
        # 기초자산은 portfolio.sector 에서 — 보유하지 않은 종목은 "" 라 접미사 규칙으로 떨어진다.
        benchmark = benchmark_for(ticker, self._sector_of(ticker))
        bench_entry = self._fetch_close_on_or_before(benchmark, as_of_date) if benchmark else None
        bench_exit = self._fetch_close_on_or_after(benchmark, target_date, today) if benchmark else None

        realized = price_return(entry, exit_p, action)
        if realized is None:
            reason = (
                "invalid entry price (<= 0)" if entry is not None and entry <= 0 else "price data missing or invalid"
            )
            log_decision_outcome(
                decision_id=decision_id,
                observation_window=window,
                tracked_as_of_date=today,
                hypothesis_validation="insufficient_data",
                notes=f"{reason} — entry={entry}, exit={exit_p}",
                run_id=ctx.run_id,
                preserve_measured=True,
            )
            return {
                "decision_id": decision_id,
                "window": window,
                "validation": "insufficient_data",
                "reason": reason,
            }

        bench_return = price_return(bench_entry, bench_exit, action)
        alpha = excess_return(realized, bench_return)

        # ─── validation rule ───
        up_thresh, down_thresh = WINDOW_THRESHOLDS[window]
        hit_threshold = realized >= up_thresh
        if hit_threshold:
            validation = "pass"
        elif realized <= down_thresh:
            validation = "reject"
        else:
            validation = "insufficient_data"

        log_decision_outcome(
            decision_id=decision_id,
            observation_window=window,
            tracked_as_of_date=today,
            entry_price=entry,
            exit_price=exit_p,
            realized_return=realized,
            benchmark_return=bench_return,
            benchmark_ticker=benchmark,
            alpha=alpha,
            hit_threshold=hit_threshold,
            hypothesis_validation=validation,
            notes=f"action={action} ticker={ticker}",
            run_id=ctx.run_id,
            preserve_measured=True,
        )

        # ─── auto-trigger HypothesisRegistry validate/reject ───
        hypothesis_id = self._extract_hypothesis_id(inputs_json)
        if hypothesis_id and validation in ("pass", "reject"):
            self._trigger_hypothesis_update(
                hypothesis_id=hypothesis_id,
                validation=validation,
                window=window,
                realized=realized,
                alpha=alpha,
                run_id=ctx.run_id,
            )

        return {
            "decision_id": decision_id,
            "ticker": ticker,
            "window": window,
            "validation": validation,
            "realized_return": realized,
            "alpha": alpha,
            "hit_threshold": hit_threshold,
            "hypothesis_id": hypothesis_id,
        }

    # ─── helpers ──────────────────────────────────────────────

    @staticmethod
    def _add_business_days(start, n: int):
        """간단 calendar-day add (주말/휴장 정확 처리는 prices 의 on_or_after 가 흡수)."""
        from datetime import timedelta

        return start + timedelta(days=n)

    @staticmethod
    def _sector_of(ticker: str) -> str:
        """portfolio 에 기록된 섹터 — 벤치마크 선택의 기초자산 판별용 (#1459). 없으면 ""."""
        rows = query(
            "SELECT sector FROM portfolio WHERE ticker = ? AND sector IS NOT NULL AND sector != '' "
            "ORDER BY updated_at DESC LIMIT 1",
            (ticker,),
        )
        return str(dict(rows[0]).get("sector") or "") if rows else ""

    @staticmethod
    def _fetch_close_on_or_before(ticker: str, date_str: str) -> Optional[float]:
        """as_of_date 이전(포함) 마지막 거래일의 close — 주말/휴장 진입일 흡수.

        PIT: `date <= as_of` 만 조회하므로 미래 정보 미사용 (lookahead 아님).
        exit 의 `_fetch_close_on_or_after` 와 대칭 — 진입은 직전 거래일, 청산은 직후 거래일.
        (기존 exact-date 조회는 주말/휴장 as_of 에서 None → insufficient_data 대량 발생 버그.)
        """
        rows = query(
            "SELECT close FROM prices WHERE ticker = ? AND date <= ? AND close IS NOT NULL ORDER BY date DESC LIMIT 1",
            (ticker, date_str),
        )
        if not rows:
            return None
        v = dict(rows[0]).get("close")
        return float(v) if isinstance(v, (float, int)) and math.isfinite(v) else None

    @staticmethod
    def _fetch_close_on_or_after(ticker: str, date_str: str, as_of: str) -> Optional[float]:
        """target_date 이후 첫 거래일의 close (주말/휴장 자동 흡수).

        `close IS NOT NULL` 로 stale NULL 행이 유효 close 를 가리는 것 방지 (entry 헬퍼와 대칭).
        """
        rows = query(
            "SELECT close FROM prices WHERE ticker = ? AND date BETWEEN ? AND ? AND close IS NOT NULL ORDER BY date LIMIT 1",
            (ticker, date_str, as_of),
        )
        if not rows:
            return None
        v = dict(rows[0]).get("close")
        return float(v) if isinstance(v, (float, int)) and math.isfinite(v) else None

    @staticmethod
    def _extract_hypothesis_id(inputs_json: str) -> Optional[str]:
        try:
            return json.loads(inputs_json or "{}").get("hypothesis_id")
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _trigger_hypothesis_update(
        hypothesis_id: str,
        validation: str,
        window: int,
        realized: float,
        alpha: Optional[float],
        run_id: str,
    ) -> None:
        """auto-validate/reject — 이미 종결된 hypothesis 는 silently skip (status machine 보존)."""
        # status check first (silent skip if not open)
        rows = query(
            "SELECT status FROM hypotheses WHERE hypothesis_id = ?",
            (hypothesis_id,),
        )
        if not rows or dict(rows[0])["status"] != "open":
            return  # 이미 validated/rejected/expired → skip

        try:
            if validation == "pass":
                metrics = {
                    "auto_trigger": "forward-outcome-tracker",
                    "observation_window": window,
                    "realized_return": realized,
                    "alpha": alpha,
                }
                validate_hypothesis(hypothesis_id, metrics)
                ForwardOutcomeTracker._publish_validation(hypothesis_id, "validated", realized, alpha, run_id)
            elif validation == "reject":
                reason = (
                    f"forward outcome reject: w={window}d "
                    f"realized={realized:.4f}, alpha={alpha if alpha is not None else 'N/A'}"
                )
                reject_hypothesis(hypothesis_id, reason)
                ForwardOutcomeTracker._publish_validation(hypothesis_id, "rejected", realized, alpha, run_id)
        except ValueError:  # status machine race / already changed → skip
            pass

    @staticmethod
    def _publish_validation(
        hypothesis_id: str,
        new_status: str,
        realized: float,
        alpha: Optional[float],
        run_id: str,
    ) -> None:
        try:
            from nuri.agents.discord.outbox import stage_rollout

            stage_rollout(
                payload={
                    "kind": f"hypothesis_{new_status}",
                    "summary": (
                        f"{hypothesis_id} → {new_status} "
                        f"realized={realized:+.4f} alpha={alpha if alpha is not None else 'N/A'}"
                    ),
                    "hypothesis_id": hypothesis_id,
                    "new_status": new_status,
                    "realized": realized,
                    "alpha": alpha,
                },
                dedupe_key=f"hyp_validation:{hypothesis_id}:{new_status}",
                actor_name="forward-outcome-tracker",
                run_id=run_id,
            )
        except Exception:  # noqa: BLE001
            # 발행 실패로 액터를 죽이지 않는다(#894) — 다만 **조용히** 넘기지도 않는다.
            logger.exception("outbox staging 실패: stage_rollout")


def main(argv: list[str] | None = None) -> int:
    """CLI: python -m nuri.agents.actors.forward_outcome_tracker {scan,last_outcome}"""
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(prog="forward-outcome-tracker")
    parser.add_argument("action", choices=["scan", "last_outcome", "track_one"])
    parser.add_argument("--decision-id", default=None)
    parser.add_argument("--observation-window", type=int, default=7)
    parser.add_argument("--max-decisions", type=int, default=100)
    args = parser.parse_args(argv)

    actor = ForwardOutcomeTracker()
    payload: dict[str, Any] = {"action": args.action}
    if args.action == "scan":
        payload["max_decisions"] = args.max_decisions
    elif args.action == "track_one":
        payload["decision_id"] = args.decision_id
        payload["observation_window"] = args.observation_window
    elif args.action == "last_outcome" and args.decision_id:
        payload["decision_id"] = args.decision_id

    result = actor.run(payload)
    print(_json.dumps(result.output, indent=2, ensure_ascii=False, default=str))
    return 0 if result.outcome in (Outcome.PASS, Outcome.WARN) else 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
