"""
Append-Only Learning Memory — SIEGE 패턴 적용.

시그널 성과를 주기적으로 스냅샷하여 누적 기록.
과거 대비 최근 성과 변화를 감지하고, 성과 하락한 시그널을 경고.

사용법:
    python -m nuri.trading.engine.memory              # 현재 상태 조회
    python -m nuri.trading.engine.memory --snapshot   # 오늘 스냅샷 저장
"""

import argparse
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from nuri.core.db import get_db, query, query_df
from nuri.core.timezone import kst_now, today_kst
from nuri.quant.validation.scorecard import read_signal_csv

logger = logging.getLogger(__name__)

REPORT_DIR = Path(__file__).parent.parent.parent.parent / "data" / "reports"

# drift 판정 — 원시 승률의 상대 변화가 아니라 "같은 종목·같은 창에 아무 날이나 진입했을 때" 대비
# 초과 승률의 변화(최근 90일 − 전체)로 판정한다. 유니버스 전체가 빠진 구간에서 모든 BUY 시그널이
# 한꺼번에 critical 로 깎이던 문제 — 2026-12 재검증에서 BUY 승률 하락 36.68pp 중 25.81pp 가
# 무작위 진입에서도 똑같이 생겼다.
BASELINE_WINDOW_DAYS = 30  # 기준선 창: 진입일 앞뒤 거래일 수
BASELINE_MAX_HOLD_DAYS = 30  # 기준선 보유기간 상한 (보유기간이 긴 크로스 청산 시그널)
DRIFT_MIN_RECENT_TRADES = 30  # 최근 표본 하한 — 미달이면 판정 보류
DRIFT_MIN_RECENT_ENTRY_DATES = 15  # 같은 날 여러 종목 진입은 독립 표본이 아니다
DRIFT_CRITICAL_PP = -15.0
DRIFT_DEGRADING_PP = -7.5
DRIFT_IMPROVING_PP = 7.5


@dataclass
class PerformanceDrift:
    """성과 변화 감지."""

    signal_id: str
    regime: str | None
    all_time_wr: float
    recent_wr: float
    drift_pct: float  # 기준선 대비 초과 승률 변화 (최근 90일 − 전체, %p). 기준선 없는 옛 스냅샷은 상대 변화 %
    status: str  # "stable", "improving", "degrading", "critical", "insufficient" (최근 표본 하한 미달 — 판정 보류)
    detail: str
    all_time_excess: float | None = None  # 기준선 대비 초과 승률 (%p)
    recent_excess: float | None = None
    recent_trades: int = 0
    recent_entry_dates: int = 0


def save_snapshot(db_path=None, results_csv: Path | None = None, *, connection=None, replace_day=False) -> int:
    """현재 시그널 성과를 strategy_memory에 스냅샷 저장. 전체 재검증만 당일 신호 통계를 교체한다.

    `results_csv` 를 주면 그 파일만 쓴다 — 재검증이 방금 만든 결과를 넘겨, 다른 날짜의 파일이
    오늘 스냅샷으로 저장되지 않게 한다 (#2211). 없으면 가장 최근 파일을 찾는다.
    """
    today = today_kst()

    # signal_results.csv에서 거래 데이터 로드
    results_csv = results_csv or _find_latest_csv("signal_results.csv")
    if results_csv is None:
        logger.warning("signal_results.csv 없음. make validate 먼저 실행.")
        return 0

    trades = read_signal_csv(results_csv)
    if trades.empty:
        return 0

    required = ["signal_id", "entry_date", "return_pct"]
    if replace_day or "ticker" in trades:
        required.append("ticker")
    if not set(required).issubset(trades) or trades[required].isna().any().any():
        raise ValueError("거래 필수값 누락")
    for field in ("signal_id", "ticker"):
        if field in trades and trades[field].astype(str).str.strip().eq("").any():
            raise ValueError(f"빈 {field}")
    trades["return_pct"] = pd.to_numeric(trades["return_pct"])
    if not np.isfinite(trades["return_pct"]).all():
        raise ValueError("비정상 수익률")
    for field in ("entry_date", "exit_date"):
        if field not in trades:
            continue
        dates = pd.to_datetime(trades[field], format="%Y-%m-%d", errors="coerce")
        if (
            dates.isna().any()
            or not dates.dt.strftime("%Y-%m-%d").eq(trades[field]).all()
            or (trades[field] > today).any()
        ):
            raise ValueError(f"잘못된 거래일: {field}")
    if "exit_date" in trades and (trades["exit_date"] < trades["entry_date"]).any():
        raise ValueError("진입일 이전 청산")

    started = time.monotonic()
    try:
        trades["baseline_win_prob"] = _baseline_win_prob(trades, db_path=db_path)
        logger.info(
            "기준선 계산 %.2fs (거래 %d건, 기준선 있음 %d건)",
            time.monotonic() - started,
            len(trades),
            int(trades["baseline_win_prob"].notna().sum()),
        )
    except Exception:
        # 기준선 없이도 스냅샷은 저장한다 — 기준선 열이 비면 detect_drift 가 기존 규칙을 쓴다
        logger.warning("기준선 계산 실패 — 이번 스냅샷은 기존 drift 규칙으로 판정된다", exc_info=True)

    # 레짐 라벨 (있으면)
    try:
        from nuri.quant.regime.strategy_map import analyze_signal_by_regime

        cross_df = analyze_signal_by_regime(db_path=db_path, results_csv=results_csv)
    except Exception:
        cross_df = pd.DataFrame()

    records = []

    # 1. 전체 기간 (all_time) — 시그널별
    for sig_id, group in trades.groupby("signal_id"):
        stats = _compute_stats(group)
        records.append(
            {
                "snapshot_date": today,
                "signal_id": sig_id,
                "regime": None,
                "period": "all_time",
                **stats,
            }
        )

    # 2. 최근 90일
    cutoff_90 = (kst_now().replace(tzinfo=None) - timedelta(days=90)).strftime("%Y-%m-%d")
    recent_90 = trades[trades["entry_date"] >= cutoff_90]
    for sig_id, group in recent_90.groupby("signal_id"):
        stats = _compute_stats(group)
        records.append(
            {
                "snapshot_date": today,
                "signal_id": sig_id,
                "regime": None,
                "period": "recent_90d",
                **stats,
            }
        )

    # 3. 최근 30일
    cutoff_30 = (kst_now().replace(tzinfo=None) - timedelta(days=30)).strftime("%Y-%m-%d")
    recent_30 = trades[trades["entry_date"] >= cutoff_30]
    for sig_id, group in recent_30.groupby("signal_id"):
        stats = _compute_stats(group)
        records.append(
            {
                "snapshot_date": today,
                "signal_id": sig_id,
                "regime": None,
                "period": "recent_30d",
                **stats,
            }
        )

    # 4. 레짐별 (교차분석 결과가 있으면)
    if not cross_df.empty:
        for _, row in cross_df.iterrows():
            records.append(
                {
                    "snapshot_date": today,
                    "signal_id": row["signal_id"],
                    "regime": row["regime"],
                    "period": "all_time",
                    "trades": int(row["trades"]),
                    "win_rate": row["win_rate"],
                    "profit_factor": row["profit_factor"],
                    "avg_return": row["avg_return"],
                    "excess_win_rate": None,
                    "baseline_trades": None,
                    "entry_dates": None,
                }
            )

    if not records:  # pragma: no cover  # invariant: trades non-empty 일 때 all_time groupby 가 반드시 1+ record 생성 — 도달 X (line 50 trades.empty check 가 선행)
        return 0

    with get_db(db_path) if connection is None else nullcontext(connection) as conn:
        if replace_day:
            conn.execute(
                "DELETE FROM strategy_memory WHERE snapshot_date = ? AND regime IS NULL "
                "AND period IN ('all_time', 'recent_90d', 'recent_30d')",
                (today,),
            )
        conn.executemany(
            """INSERT OR REPLACE INTO strategy_memory
               (snapshot_date, signal_id, regime, period, trades, win_rate, profit_factor, avg_return,
                excess_win_rate, baseline_trades, entry_dates)
               VALUES (:snapshot_date, :signal_id, :regime, :period, :trades, :win_rate, :profit_factor, :avg_return,
                       :excess_win_rate, :baseline_trades, :entry_dates)""",
            records,
        )
        return len(records)


def detect_drift(db_path=None) -> list[PerformanceDrift]:
    """전체 기간 대비 최근 성과 변화를 감지."""
    rows = query(
        "SELECT signal_id, period, win_rate, trades, excess_win_rate, baseline_trades, entry_dates "
        "FROM strategy_memory WHERE regime IS NULL AND period IN ('all_time', 'recent_90d') "
        "AND snapshot_date = (SELECT COALESCE(MAX(CASE WHEN period = 'all_time' THEN snapshot_date END), MAX(snapshot_date)) FROM strategy_memory "
        "WHERE regime IS NULL AND period IN ('all_time', 'recent_90d')) ORDER BY id",
        db_path=db_path,
    )
    all_map = {}
    recent_map = {}
    for row in rows:
        signal = row["signal_id"]
        if row["period"] == "all_time":
            all_map[signal] = row
            # save_snapshot 은 전체 행부터 쓴다. 재실행에 최근 거래가 없으면 이전 값을 버린다.
            recent_map.pop(signal, None)
        else:
            recent_map[signal] = row

    drifts = []
    for sig_id, at in all_map.items():
        rc = recent_map.get(sig_id)
        if not rc:
            continue
        if at["entry_dates"] is None or rc["entry_dates"] is None:
            # 기준선을 계산하지 않은 스냅샷(migration 81 전, 또는 기준선 계산 실패) —
            # 다음 재검증까지 기존 상대 변화 규칙을 그대로 쓴다
            if at["win_rate"] == 0:
                continue
            drifts.append(_legacy_drift(at, rc))
        else:
            drifts.append(_judge_drift(at, rc))

    # critical/degrading 우선
    order = {"critical": 0, "degrading": 1, "improving": 2, "stable": 3, "insufficient": 4}
    drifts.sort(key=lambda d: order.get(d.status, 9))
    return drifts


def _legacy_drift(at: dict, rc: dict) -> PerformanceDrift:
    """기준선 열이 없는 스냅샷용 — 원시 승률의 상대 변화(%) 규칙. 다음 재검증이 기준선을 채우면 쓰이지 않는다."""
    drift_wr = (rc["win_rate"] - at["win_rate"]) / at["win_rate"] * 100

    if drift_wr < -30:
        status = "critical"
        detail = f"승률 {drift_wr:+.0f}% 급락 (전체 {at['win_rate']:.0%} → 최근 {rc['win_rate']:.0%})"
    elif drift_wr < -15:
        status = "degrading"
        detail = f"승률 {drift_wr:+.0f}% 하락 (전체 {at['win_rate']:.0%} → 최근 {rc['win_rate']:.0%})"
    elif drift_wr > 15:
        status = "improving"
        detail = f"승률 {drift_wr:+.0f}% 개선 (전체 {at['win_rate']:.0%} → 최근 {rc['win_rate']:.0%})"
    else:
        status = "stable"
        detail = f"승률 변화 {drift_wr:+.0f}% (안정)"

    return PerformanceDrift(
        signal_id=at["signal_id"],
        regime=None,
        all_time_wr=at["win_rate"],
        recent_wr=rc["win_rate"],
        drift_pct=round(drift_wr, 1),
        status=status,
        detail=detail,
        recent_trades=rc["trades"] or 0,
    )


def _judge_drift(at: dict, rc: dict) -> PerformanceDrift:
    """전체 vs 최근 90일 기준선 대비 초과 승률의 변화로 drift 판정.

    표본 하한은 기준선이 있는 거래만 센다 — 초과 승률이 그 거래들로만 계산되기 때문이다.
    하한 미달이거나 기준선이 하나도 없으면 판정 보류."""
    n, days = rc["baseline_trades"] or 0, rc["entry_dates"] or 0
    common = {
        "signal_id": at["signal_id"],
        "regime": None,
        "all_time_wr": at["win_rate"],
        "recent_wr": rc["win_rate"],
        "drift_pct": 0.0,
        "recent_trades": n,
        "recent_entry_dates": days,
    }
    floor = f"(하한 {DRIFT_MIN_RECENT_TRADES}건·{DRIFT_MIN_RECENT_ENTRY_DATES}일)"
    if at["excess_win_rate"] is None or rc["excess_win_rate"] is None:
        return PerformanceDrift(
            **common, status="insufficient", detail=f"기준선 있는 최근 거래 {n}건 {floor} — 판정 보류"
        )

    at_pp, rc_pp = at["excess_win_rate"] * 100, rc["excess_win_rate"] * 100
    change = rc_pp - at_pp  # 판정은 반올림 전 값으로 — 경계 근처에서 반올림이 등급을 바꾸지 않게
    common.update(drift_pct=round(change, 1), all_time_excess=round(at_pp, 1), recent_excess=round(rc_pp, 1))
    excess = f"기준선 대비 초과 승률 {at_pp:+.1f}%p → 최근 {rc_pp:+.1f}%p ({change:+.1f}%p)"

    if n < DRIFT_MIN_RECENT_TRADES or days < DRIFT_MIN_RECENT_ENTRY_DATES:
        status = "insufficient"
        detail = f"기준선 있는 최근 거래 {n}건·진입일 {days}일 {floor} — 판정 보류. {excess}"
    elif change < DRIFT_CRITICAL_PP:
        status, detail = "critical", f"급락: {excess}"
    elif change < DRIFT_DEGRADING_PP:
        status, detail = "degrading", f"하락: {excess}"
    elif change > DRIFT_IMPROVING_PP:
        status, detail = "improving", f"개선: {excess}"
    else:
        status, detail = "stable", f"안정: {excess}"
    return PerformanceDrift(**common, status=status, detail=detail)


def _baseline_win_prob(trades: pd.DataFrame, db_path=None) -> pd.Series:
    """거래별 기준선 승률 — 같은 종목에서 진입일 앞뒤 BASELINE_WINDOW_DAYS 거래일의 모든 날에
    같은 보유기간으로 진입했을 때 시그널 방향으로 이긴 비율. 가격이 없거나 컬럼이 없으면 NaN."""
    result = pd.Series(np.nan, index=trades.index)
    if not {"ticker", "holding_days"} <= set(trades.columns):
        return result

    from nuri.core.signal_config import list_sell_signals

    sell = trades["signal_id"].isin(list_sell_signals())
    # 보유기간이 비었거나 비정상(NaN·inf)인 거래는 기준선 없이 둔다 — 한 행 때문에 전체 계산이
    # 실패하면 모든 시그널이 이전 규칙으로 돌아간다
    raw_hold = pd.to_numeric(trades["holding_days"], errors="coerce")
    usable = trades[np.isfinite(raw_hold)]
    hold = raw_hold[usable.index].clip(lower=1, upper=BASELINE_MAX_HOLD_DAYS).astype(int)
    window = 2 * BASELINE_WINDOW_DAYS + 1
    for ticker, group in usable.groupby("ticker"):
        prices = query_df("SELECT date, close FROM prices WHERE ticker = ? ORDER BY date", (ticker,), db_path=db_path)
        if prices.empty:
            continue
        close = prices["close"].astype(float)
        for h in hold[group.index].unique():
            future = close.shift(-h)
            up = pd.Series(np.where(future.isna(), np.nan, (future > close).astype(float)))
            down = pd.Series(np.where(future.isna(), np.nan, (future < close).astype(float)))
            up_rate = dict(zip(prices["date"], up.rolling(window, center=True, min_periods=1).mean()))
            down_rate = dict(zip(prices["date"], down.rolling(window, center=True, min_periods=1).mean()))
            for idx in group.index[hold[group.index] == h]:
                rate = down_rate if sell[idx] else up_rate
                result[idx] = rate.get(trades.at[idx, "entry_date"], np.nan)
    return result


def _compute_stats(group: pd.DataFrame) -> dict:
    returns = group["return_pct"]
    wins = (returns > 0).sum()
    gain = returns[returns > 0].sum()
    loss = abs(returns[returns < 0].sum())
    pf = gain / loss if loss > 0 else float("inf")
    return {
        "trades": len(group),
        "win_rate": round(wins / len(group), 3) if len(group) > 0 else 0,
        "profit_factor": round(pf, 2) if pf != float("inf") else 99.99,
        "avg_return": round(float(returns.mean()), 2),
        **_excess_stats(group),
    }


def _excess_stats(group: pd.DataFrame) -> dict:
    """기준선이 있는 거래만으로 초과 승률(비율)·거래 수·서로 다른 진입일 수.

    기준선을 계산하지 않았으면 셋 다 None(→ 기존 규칙), 계산했는데 하나도 없으면 초과 승률만 None(→ 판정 보류)."""
    if "baseline_win_prob" not in group:
        return {"excess_win_rate": None, "baseline_trades": None, "entry_dates": None}
    valid = group[group["baseline_win_prob"].notna()]
    excess = ((valid["return_pct"] > 0).astype(float) - valid["baseline_win_prob"]).mean() if len(valid) else None
    return {
        "excess_win_rate": None if excess is None else round(float(excess), 4),
        "baseline_trades": len(valid),
        "entry_dates": int(valid["entry_date"].nunique()),
    }


def _find_latest_csv(filename: str) -> Path | None:
    if not REPORT_DIR.exists():
        return None
    for d in sorted(REPORT_DIR.iterdir(), reverse=True):
        candidate = d / filename
        if candidate.exists():
            return candidate
    return None


def print_memory_status(drifts: list[PerformanceDrift]) -> None:
    if not drifts:
        print("학습 메모리 없음 (--snapshot으로 스냅샷 먼저 저장)")
        return

    print(f"\n{'=' * 60}")
    print("  Strategy Learning Memory — Performance Drift")
    print(f"{'=' * 60}")
    print(f"  {'Signal':<18} {'Status':<12} {'AllTime':>8} {'Recent':>8} {'Drift(pp)':>9}")
    print(f"  {'-' * 56}")

    for d in drifts:
        status_icon = {
            "critical": "[!!!]",
            "degrading": "[!!]",
            "improving": "[+]",
            "stable": "[=]",
            "insufficient": "[?]",
        }
        print(
            f"  {d.signal_id:<18} {status_icon.get(d.status, '')} {d.status:<8} "
            f"{d.all_time_wr:>7.0%} {d.recent_wr:>7.0%} {d.drift_pct:>+8.1f}"
        )
    print()

    critical = [d for d in drifts if d.status in ("critical", "degrading")]
    if critical:
        print(f"  ⚠ 성과 하락 시그널 {len(critical)}개:")
        for d in critical:
            print(f"    {d.signal_id}: {d.detail}")
        print()


def main(argv: list[str] | None = None) -> int:
    """CLI entry — argparse + 오케스트레이션 (testable)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Nuri-Quant Strategy Learning Memory")
    parser.add_argument("--snapshot", action="store_true", help="오늘 스냅샷 저장")
    args = parser.parse_args(argv)

    if args.snapshot:
        from nuri.core.db import init_db

        init_db()
        n = save_snapshot()
        logger.info(f"스냅샷 {n}건 저장")

    drifts = detect_drift()
    print_memory_status(drifts)
    return 0


if __name__ == "__main__":  # pragma: no cover  # invariant: 표준 entry idiom — main() 이 testable
    raise SystemExit(main())
