"""시그널 후보 + 스코어카드 API."""

import logging
import math
import re
from dataclasses import asdict

from fastapi import APIRouter, Depends, Query

from nuri.api.limits import heavy_slot
from nuri.core.db import DatabaseError, query
from nuri.core.timezone import today_kst

logger = logging.getLogger(__name__)

router = APIRouter(tags=["signals"])

_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _sanitize_records(df) -> list[dict]:
    """NaN·±inf → None (JSON 직렬화 호환). 값마다 판정한다 — 프레임 단위 replace/where 는
    dtype 에 따라 결과가 달라서, inf 가 없는 float 컬럼의 NaN 을 그대로 남겼다 (#1829).
    """
    return [
        {k: None if isinstance(v, float) and not math.isfinite(v) else v for k, v in row.items()}
        for row in df.to_dict(orient="records")
    ]


def _load_excess_snapshot() -> tuple[str | None, dict[str, dict[str, dict]]]:
    """최신 `strategy_memory` 스냅샷의 초과 승률 — (스냅샷 날짜, {signal_id: {period: 값}}).

    초과 승률은 같은 종목에 아무 날이나 진입했을 때 대비다 (시장 대비가 아니다). `detect_drift()` 는
    최근 행이 없는 시그널을 버리므로 쓰지 않는다. 같은 날 재실행 행은 id 가 큰 쪽이 이긴다.
    표시용이라 읽기에 실패해도 엔드포인트는 값 없이 응답한다.
    """
    from nuri.trading.engine.memory import DRIFT_MIN_RECENT_ENTRY_DATES, DRIFT_MIN_RECENT_TRADES

    try:
        rows = query(
            "SELECT snapshot_date, signal_id, period, excess_win_rate, baseline_trades, entry_dates "
            "FROM strategy_memory WHERE regime IS NULL AND period IN ('all_time', 'recent_90d') "
            "AND snapshot_date = (SELECT COALESCE(MAX(CASE WHEN period = 'all_time' THEN snapshot_date END), MAX(snapshot_date)) FROM strategy_memory "
            "WHERE regime IS NULL AND period IN ('all_time', 'recent_90d')) ORDER BY id"
        )
    except DatabaseError:
        logger.exception("초과 승률 스냅샷 조회 실패 — 값 없이 응답한다")
        return None, {}

    signals: dict[str, dict[str, dict]] = {}
    for r in rows:
        if r["period"] == "all_time":
            signals.pop(r["signal_id"], None)  # 재실행 전 recent_90d 와 섞지 않는다
        trades, days = r["baseline_trades"], r["entry_dates"]
        if trades is None or days is None:
            # 기준선을 계산하지 않은 스냅샷(migration 81 전, 계산 실패) — 같은 날 앞선 실행의 값도 남기지 않는다
            signals.get(r["signal_id"], {}).pop(r["period"], None)
            continue
        value = {"excess_win_rate": r["excess_win_rate"], "baseline_trades": trades, "entry_dates": days}
        if r["period"] == "recent_90d":
            value["small_sample"] = trades < DRIFT_MIN_RECENT_TRADES or days < DRIFT_MIN_RECENT_ENTRY_DATES
        signals.setdefault(r["signal_id"], {})[r["period"]] = value
    return (rows[0]["snapshot_date"] if rows else None), signals


def _excess_fields(signal_id: str, snapshot_date: str | None, signals: dict[str, dict[str, dict]]) -> dict:
    """시그널 한 행에 덧붙일 필드. 값이 없어도 키와 모양은 같다."""
    empty = {"excess_win_rate": None, "baseline_trades": None, "entry_dates": None}
    periods = signals.get(signal_id, {})
    return {
        "excess_all_time": periods.get("all_time", empty),
        "excess_recent_90d": periods.get("recent_90d", {**empty, "small_sample": None}),
        "excess_snapshot_date": snapshot_date,
    }


@router.get("/candidates", dependencies=[Depends(heavy_slot)])
def get_candidates(days: int = Query(5, ge=1, le=30)):
    """시그널 기반 매매 후보. buy/sell 카운트는 actionable tier 만 (B-2-ext)."""
    from nuri.trading.recommend.candidates import TIER_ACTIONABLE, screen_candidates

    candidates = screen_candidates(lookback_days=days)
    actionable = [c for c in candidates if c.tier == TIER_ACTIONABLE and c.regime_fit]
    snapshot_date, excess = _load_excess_snapshot()
    return {
        "candidates": [{**asdict(c), **_excess_fields(c.signal_id, snapshot_date, excess)} for c in candidates],
        "count": len(candidates),
        "buy": sum(1 for c in actionable if c.direction == "BUY"),
        "sell": sum(1 for c in actionable if c.direction == "SELL"),
    }


@router.get("/scorecard")
def get_scorecard():
    """시그널 스코어카드 (최신 CSV)."""
    from pathlib import Path

    from nuri.quant.validation.scorecard import read_signal_csv

    report_dir = Path(__file__).parent.parent.parent.parent / "data" / "reports"
    if not report_dir.exists():
        return {"error": "report 디렉토리 없음"}

    today = today_kst()
    dated = [d for d in report_dir.iterdir() if d.is_dir() and _DATE_DIR_RE.match(d.name) and d.name <= today]
    for d in sorted(dated, key=lambda p: p.name, reverse=True):
        csv = d / "signal_scorecard.csv"
        if csv.exists():
            df = read_signal_csv(csv)
            total = df[df["ticker"].isna()].drop(columns=["ticker"])
            records = _sanitize_records(total)
            snapshot_date, excess = _load_excess_snapshot()
            if snapshot_date != d.name:  # 다른 백테스트의 값을 이 스코어카드 옆에 놓지 않는다
                snapshot_date, excess = None, {}
            for row in records:
                if "signal_id" in row:
                    row.update(_excess_fields(row["signal_id"], snapshot_date, excess))
            return {
                "scorecard": records,
                "date": d.name,
            }

    return {"error": "signal_scorecard.csv 없음 (make validate 먼저 실행)"}


@router.get("/cross-analysis")
def get_cross_analysis():
    """시그널 × 레짐 교차분석."""
    from nuri.quant.regime.strategy_map import analyze_signal_by_regime

    df = analyze_signal_by_regime()
    if df.empty:
        return {"error": "교차분석 데이터 없음"}
    return {"data": _sanitize_records(df)}
