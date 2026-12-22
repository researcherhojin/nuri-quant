"""
D-1: 시장 레짐 분류기 — Bull/Bear/Sideways x High/Low Volatility.

임계값은 과거 252일(1년) 롤링 분위수에서 동적으로 결정.
히스테리시스로 잦은 레짐 전환 방지.

사용법:
    python -m nuri.quant.regime.classifier
    python -m nuri.quant.regime.classifier --history
"""

import argparse
import logging
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from nuri.core.brief_scope import memo
from nuri.core.db import query, query_df
from nuri.core.timezone import today_kst

logger = logging.getLogger(__name__)

REPORT_DIR = Path(__file__).parent.parent.parent.parent / "data" / "reports"

MARKET_TICKER = "SPY"

# 히스테리시스: 레짐 전환에 필요한 최소 연속 확인 일수
# VIX 25+ 고변동 시 적응적으로 2일로 단축 (빠른 전환)
HYSTERESIS_DAYS = 5
HYSTERESIS_DAYS_HIGH_VOL = 2
VIX_HIGH_VOL_THRESHOLD = 25

# 동적 임계값 계산에 사용할 롤링 윈도우 (거래일)
LOOKBACK_WINDOW = 252


@dataclass
class RegimeState:
    """시장 레짐 상태."""

    date: str
    trend: str  # "bull", "bear", "sideways"
    volatility: str  # "high", "low"
    regime: str  # "bull_low_vol" 등
    confidence: float  # 0.0 ~ 1.0
    details: dict  # 개별 지표 값 + 사용된 임계값


# ═══════════════════════════════════════════════════════
# 동적 임계값 계산
# ═══════════════════════════════════════════════════════


def compute_dynamic_thresholds(db_path=None, date: str | None = None) -> dict:
    """과거 데이터의 분위수에서 임계값을 도출.

    VIX: 중앙값(50th pctile)을 high/low 경계로 사용.
    SMA gap: 표준편차의 0.5배를 sideways 범위로 사용.
    BB Width: 중앙값을 vol 보조 경계로 사용.
    """
    date_filter = f"AND date <= '{date}'" if date else ""

    # VIX 이력
    vix_df = query_df(
        f"SELECT value FROM macro WHERE indicator = 'vix' {date_filter} ORDER BY date DESC LIMIT {LOOKBACK_WINDOW}",
        db_path=db_path,
    )

    if not vix_df.empty and len(vix_df) >= 20:
        vix_median = float(vix_df["value"].median())
        vix_p75 = float(vix_df["value"].quantile(0.75))
    else:
        # VIX 데이터 부족 시 역사적 기본값
        vix_median = 18.0
        vix_p75 = 24.0

    # SPY SMA gap 이력 → sideways 범위 결정
    spy_df = query_df(
        f"SELECT date, close FROM prices WHERE ticker = ? {date_filter} ORDER BY date",
        (MARKET_TICKER,),
        db_path=db_path,
    )

    if not spy_df.empty and len(spy_df) >= 250:
        close = spy_df["close"]
        sma50 = close.rolling(50).mean()
        sma200 = close.rolling(200).mean()
        gap_pct = ((sma50 - sma200) / sma200 * 100).dropna()

        if len(gap_pct) >= 50:
            gap_std = float(gap_pct.std())
            sideways_threshold = max(1.0, gap_std * 0.5)  # 최소 1%

            # BB Width 이력
            sma20 = close.rolling(20).mean()
            bb_std = close.rolling(20).std()
            bb_width = (4 * bb_std / sma20 * 100).dropna()
            bb_median = float(bb_width.tail(LOOKBACK_WINDOW).median()) if len(bb_width) >= 50 else 6.0
        else:  # pragma: no cover — defensive: 250+ 행 + sma200(199) → gap_pct 항상 ≥51, 도달 불가
            sideways_threshold = 2.0
            bb_median = 6.0
    else:
        sideways_threshold = 2.0
        bb_median = 6.0

    return {
        "vix_threshold": round(vix_median, 1),
        "vix_bear_threshold": round(vix_p75, 1),
        "sideways_pct": round(sideways_threshold, 2),
        "bb_width_threshold": round(bb_median, 2),
    }


# ═══════════════════════════════════════════════════════
# 지표 로딩
# ═══════════════════════════════════════════════════════


def _load_spy_series(date: str | None = None, db_path=None) -> pd.DataFrame | None:
    """SPY 전체 시계열 + 지표 계산."""
    date_filter = f"AND date <= '{date}'" if date else ""
    df = query_df(
        f"SELECT date, close FROM prices WHERE ticker = ? {date_filter} ORDER BY date",
        (MARKET_TICKER,),
        db_path=db_path,
    )
    if df.empty or len(df) < 200:
        return None

    close = df["close"]
    df["sma50"] = close.rolling(50).mean()
    df["sma200"] = close.rolling(200).mean()
    df["sma20"] = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    df["bb_width"] = 4 * bb_std / df["sma20"] * 100

    # RSI
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss
    df["rsi"] = 100 - (100 / (1 + rs))

    # SMA50 20일 기울기 (%)
    df["sma50_slope"] = df["sma50"].pct_change(20) * 100

    return df


def _get_vix(date: str | None = None, db_path=None) -> float | None:
    date_filter = f"AND date <= '{date}'" if date else ""
    rows = query(
        f"SELECT value FROM macro WHERE indicator = 'vix' {date_filter} ORDER BY date DESC LIMIT 1",
        db_path=db_path,
    )
    return rows[0]["value"] if rows else None


def _load_vix_asof(db_path=None) -> Callable[[str], float | None]:
    """VIX 전체를 한 번 읽고 `_get_vix(date)` 와 같은 값을 주는 조회 함수를 돌려준다.

    날짜마다 `_get_vix` 를 부르면 그때마다 DB 연결을 새로 연다 (#2273). `query_df` 를 쓰지 않는다 —
    NULL 이 NaN 으로 바뀌면 `vix is not None` 을 통과해 BB 폭 폴백 대신 "high" 로 분류된다.
    """
    rows = query("SELECT date, value FROM macro WHERE indicator = 'vix' ORDER BY date", db_path=db_path)
    dates = [r["date"] for r in rows]

    def asof(date: str) -> float | None:
        # date 이하의 마지막 행. 그 행이 NULL 이면 더 과거 값으로 메우지 않고 None
        idx = bisect_right(dates, date)
        return rows[idx - 1]["value"] if idx else None

    return asof


def _get_fear_greed(date: str | None = None, db_path=None) -> float | None:
    date_filter = f"AND date <= '{date}'" if date else ""
    rows = query(
        f"SELECT value FROM macro WHERE indicator = 'fear_greed' {date_filter} ORDER BY date DESC LIMIT 1",
        db_path=db_path,
    )
    return rows[0]["value"] if rows else None


# ═══════════════════════════════════════════════════════
# 레짐 분류
# ═══════════════════════════════════════════════════════


def _classify_single(close, sma50, sma200, vix, bb_width, thresholds) -> tuple[str, str]:
    """단일 시점의 추세 + 변동성 판별 (히스테리시스 없이)."""
    sma_diff_pct = (sma50 - sma200) / sma200 * 100 if sma200 > 0 else 0
    sideways_th = thresholds["sideways_pct"]

    # 추세 판별: 가격 위치 + SMA 크로스 + sideways 범위
    price_above_sma200 = close > sma200
    sma50_above_sma200 = sma50 > sma200

    if abs(sma_diff_pct) < sideways_th:
        trend = "sideways"
    elif price_above_sma200 and sma50_above_sma200:
        trend = "bull"
    elif not price_above_sma200 and not sma50_above_sma200:
        trend = "bear"
    else:
        trend = "sideways"  # 혼조

    # 변동성 판별
    vix_th = thresholds["vix_bear_threshold"] if trend == "bear" else thresholds["vix_threshold"]
    if vix is not None:
        volatility = "low" if vix < vix_th else "high"
    else:
        bb_th = thresholds["bb_width_threshold"]
        volatility = "low" if bb_width < bb_th else "high"

    return trend, volatility


# ═══════════════════════════════════════════════════════
# 특수 레짐 감지 (우선순위: euphoria > stagflation > recovery > sector_rotation)
# ═══════════════════════════════════════════════════════

# 특수 레짐 → 포지션 사이징 매핑 (strategy_map 호환)
SPECIAL_REGIME_SIZING = {
    "euphoria": "defensive",  # 과열 → 방어적 (과매수 경고)
    "stagflation": "minimal",  # 침체+인플레 → 최소
    "recovery": "aggressive",  # 회복 초기 → 공격적
    "sector_rotation": "normal",  # 섹터 순환 → 중립
}

# Explicit regime enumeration — single source of truth for "10 regimes (6 base + 4 special)"
# claims in README / STRATEGY / ARCHITECTURE. Keep this in sync with the classifier
# logic: base regimes are generated from {trend} × {volatility} (`f"{trend}_{volatility}_vol"`
# in classify()), and special regimes are the keys of SPECIAL_REGIME_SIZING.
BASE_REGIMES: tuple[str, ...] = (
    "bull_low_vol",
    "bull_high_vol",
    "bear_low_vol",
    "bear_high_vol",
    "sideways_low_vol",
    "sideways_high_vol",
)
SPECIAL_REGIMES: tuple[str, ...] = tuple(SPECIAL_REGIME_SIZING.keys())
ALL_REGIMES: tuple[str, ...] = BASE_REGIMES + SPECIAL_REGIMES  # 6 + 4 = 10

#: 레짐을 알 수 없을 때의 라벨 — `classify_regime()` 이 `None` 을 돌려준 경우
#: (SPY 데이터 120시간 초과 · 히스토리 200일 미만 · 분류 실패).
#:
#: **의도적으로 `ALL_REGIMES` 의 원소가 아니다.** config 의 레짐별 조정 표
#: (`buy_signals.yaml` 의 `quality_bar.per_regime` / `allocation.total_pct_by_regime`)
#: 에 절대 매치되지 않아야 하기 때문이다 — 미상은 완화도 강화도 받으면 안 된다.
#:
#: 이 상수가 생기기 전에는 소비자가 미상을 `"neutral"` 로 표기했고, 그 문자열이
#: `total_pct_by_regime` 에 `0.40` 으로 **존재해서** 레짐 미상이 표에서 가장 공격적인
#: 배분을 받았다 (#1131). VIX 미상을 `20.0` 으로 메우지 않는 것과 같은 이유다 (#753):
#: 모르는 것을 아는 값으로 둔갑시키지 않는다.
UNKNOWN_REGIME = "unknown"


def canonical_regime_or_none(value: str | None) -> str | None:
    """ALL_REGIMES 원소만 통과, 그 외(빈문자열·free-text)는 None (#832).

    recommendations.regime 컬럼은 canonical 10-regime 값 또는 NULL 만 허용 —
    "" / "[recovery] 비중 축소" 같은 free-text 유입이 라벨 커버리지 3% 의 원인이었음.
    진단 전용 라벨 (STRATEGY §3.11 이 regime 을 판정 축에서 제외).
    """
    return value if value in ALL_REGIMES else None


def _detect_euphoria(vix: float | None, fear_greed: float | None) -> bool:
    """VIX < 12 AND Fear&Greed > 80 → 시장 과열."""
    if vix is None or fear_greed is None:
        return False
    return bool(vix < 12 and fear_greed > 80)


def _detect_stagflation(db_path=None, date: str | None = None) -> bool:
    """CPI > 4% AND GDP < 1% → 스태그플레이션. GDP 없으면 graceful skip."""
    date_filter = f"AND date <= '{date}'" if date else ""
    # CPI (연간 변화율)
    cpi_rows = query(
        f"SELECT value FROM macro WHERE indicator = 'cpi_yoy' {date_filter} ORDER BY date DESC LIMIT 1",
        db_path=db_path,
    )
    if not cpi_rows:
        return False
    cpi = cpi_rows[0]["value"]

    # GDP (실질 성장률) — 수집 안 되어 있을 수 있음
    gdp_rows = query(
        f"SELECT value FROM macro WHERE indicator = 'gdp_growth' {date_filter} ORDER BY date DESC LIMIT 1",
        db_path=db_path,
    )
    if not gdp_rows:
        logger.debug("GDP 데이터 미수집 → stagflation 감지 건너뜀")
        return False
    gdp = gdp_rows[0]["value"]

    return bool(cpi > 4 and gdp < 1)


def _detect_recovery(spy_df: pd.DataFrame) -> bool:
    """SMA200 장기 하락 후 SMA50 상향돌파 (200일 lookback).

    조건: 200일 전 SMA50 < SMA200 (장기 하락 상태) AND 현재 SMA50 >= SMA200 (돌파).
    """
    if spy_df is None or len(spy_df) < 250:
        return False

    latest = spy_df.iloc[-1]
    sma50_now = latest.get("sma50")
    sma200_now = latest.get("sma200")

    if pd.isna(sma50_now) or pd.isna(sma200_now):
        return False

    # 200일 전 시점 확인
    past_idx = len(spy_df) - 200
    if past_idx < 0:  # pragma: no cover — defensive: line 267 가 < 250 차단, 도달 불가
        return False
    past = spy_df.iloc[past_idx]
    sma50_past = past.get("sma50")
    sma200_past = past.get("sma200")

    if pd.isna(sma50_past) or pd.isna(sma200_past):
        return False

    # 200일 전 SMA50 < SMA200 (하락장이었음) AND 현재 SMA50 >= SMA200 (돌파)
    return bool(sma50_past < sma200_past and sma50_now >= sma200_now)


def _detect_sector_rotation(db_path=None, date: str | None = None) -> bool:
    """SPY 횡보(±2%) + 섹터 ETF 중 하나라도 3%+ 수익 → 섹터 순환.

    20일 수익률 기준. 섹터 ETF 가격이 없거나 SPY 와 같은 날로 끝나지 않으면 graceful skip —
    ETF 수집이 멈추면 몇 주 전 창의 수익률이 오늘 SPY 와 비교돼 가짜 순환이 나온다 (#1631).
    """
    date_filter = f"AND date <= '{date}'" if date else ""

    # SPY 20일 수익률
    spy_prices = query(
        f"SELECT date, close FROM prices WHERE ticker = 'SPY' {date_filter} ORDER BY date DESC LIMIT 21",
        db_path=db_path,
    )
    if len(spy_prices) < 21:
        return False
    spy_ret = (spy_prices[0]["close"] - spy_prices[-1]["close"]) / spy_prices[-1]["close"] * 100
    if abs(spy_ret) > 2:
        return False  # SPY가 횡보가 아님
    spy_latest = spy_prices[0]["date"]

    # 섹터 ETF 중 하나라도 3%+ 수익
    sector_etfs = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLU", "XLY", "XLC", "XLRE"]
    for etf in sector_etfs:
        etf_prices = query(
            f"SELECT date, close FROM prices WHERE ticker = ? {date_filter} ORDER BY date DESC LIMIT 21",
            (etf,),
            db_path=db_path,
        )
        if len(etf_prices) < 21:
            continue
        if etf_prices[0]["date"] != spy_latest:
            logger.debug("%s 창 끝 %s ≠ SPY %s → 섹터 순환 판정에서 제외", etf, etf_prices[0]["date"], spy_latest)
            continue
        etf_ret = (etf_prices[0]["close"] - etf_prices[-1]["close"]) / etf_prices[-1]["close"] * 100
        if etf_ret > 3:
            return True

    return False


_freshness_warned = False


def _check_data_freshness(db_path=None) -> bool:
    """SPY 데이터 신선도 체크. 주말/공휴일 감안 120시간(5일) 허용.

    금요일 마감 → 월요일 아침 = 63시간, 월요일 오후 = 78시간.
    3연휴(금→화) = 96시간. 120시간이면 대부분의 주말+공휴일 커버.

    Returns:
        True: 데이터 신선. False: 데이터 부재 또는 120시간 초과 (분석 차단).
    """
    global _freshness_warned
    from nuri.core.db import query as _query

    rows = _query(
        "SELECT MAX(date) as latest FROM prices WHERE ticker = 'SPY'",
        db_path=db_path,
    )
    if not rows or not rows[0]["latest"]:
        return False
    from datetime import datetime

    from nuri.core.timezone import kst_now

    latest = datetime.strptime(rows[0]["latest"], "%Y-%m-%d")
    # KST 기준으로 신선도 비교 (naive datetime 통일)
    age_hours = (kst_now().replace(tzinfo=None) - latest).total_seconds() / 3600
    # 주말+공휴일 감안: 금요일 데이터 → 화요일 체크 = 96시간, 120시간이면 충분
    if age_hours > 120:
        if not _freshness_warned:
            logger.warning("SPY 데이터 %d시간 경과 (max 120h). 수집 필요: make collect", int(age_hours))
            _freshness_warned = True
        return False
    return True


def classify_regime(date: str | None = None, db_path=None) -> RegimeState | None:
    """시장 레짐 분류 (동적 임계값 + 히스테리시스). 브리프 범위 안에서는 (date, db) 당 한 번 (#1499)."""
    # 키: (모드, 날짜, DB). date=None 은 "라이브(신선도 검사 포함)" 이고 date=오늘 은 "as-of" 라 의미가 달라 같은 키를
    # 쓰면 안 되고, 라이브 키에는 KST 날짜를 박아 자정을 넘긴 범위가 어제 레짐을 재사용하지 않게 한다. db_path 는
    # None 과 경로 문자열 "None" 을 구분하기 위해 str() 로 뭉개지 않는다 (Codex #1499 P1/P2).
    # **Test:** `tests/quant/regime/test_classify_regime_memo_key.py::TestRegimeMemoKey`
    mode = "live" if date is None else "asof"
    key = ("regime", mode, date if date is not None else today_kst(), None if db_path is None else str(db_path))
    return memo(key, lambda: _classify_regime_uncached(date, db_path))


def _classify_regime_uncached(date: str | None = None, db_path=None) -> RegimeState | None:
    # 데이터 신선도 체크: SPY 가 120시간 초과로 낡았으면 분석 차단 (`_check_data_freshness`)
    if date is None:
        if not _check_data_freshness(db_path):
            logger.warning("SPY 데이터 신선도 미충족. 레짐 분류 차단.")
            return None

    spy_df = _load_spy_series(date, db_path)
    if spy_df is None:
        logger.warning("SPY 기술적 데이터 부족 (최소 200일 필요)")
        return None

    thresholds = compute_dynamic_thresholds(db_path, date)
    vix = _get_vix(date, db_path)
    fear_greed = _get_fear_greed(date, db_path)

    latest = spy_df.iloc[-1]
    close = latest["close"]
    sma50 = latest["sma50"]
    sma200 = latest["sma200"]
    rsi = float(latest["rsi"]) if pd.notna(latest["rsi"]) else None
    bb_width = float(latest["bb_width"]) if pd.notna(latest["bb_width"]) else 0
    sma50_slope = float(latest["sma50_slope"]) if pd.notna(latest["sma50_slope"]) else 0

    # ── 적응형 히스테리시스: VIX 25+ 시 2일, 그 외 5일 ──
    hyst_days = HYSTERESIS_DAYS_HIGH_VOL if (vix and vix >= VIX_HIGH_VOL_THRESHOLD) else HYSTERESIS_DAYS
    if len(spy_df) >= hyst_days + 200:
        recent_trends = []
        recent_vols = []
        for i in range(-hyst_days, 0):
            row = spy_df.iloc[i]
            if pd.isna(row["sma50"]) or pd.isna(row["sma200"]):
                continue
            # 각 날짜의 실제 VIX 조회 (히스테리시스 윈도우 2~5일이므로 비용 무시 가능)
            row_date = spy_df["date"].iloc[i]
            day_vix = _get_vix(date=row_date, db_path=db_path) if row_date else vix
            t, v = _classify_single(
                row["close"],
                row["sma50"],
                row["sma200"],
                day_vix,
                float(row["bb_width"]) if pd.notna(row["bb_width"]) else 0,
                thresholds,
            )
            recent_trends.append(t)
            recent_vols.append(v)

        if recent_trends:
            # 다수결
            from collections import Counter

            trend_counts = Counter(recent_trends)
            vol_counts = Counter(recent_vols)
            trend = trend_counts.most_common(1)[0][0]
            volatility = vol_counts.most_common(1)[0][0]
        else:  # pragma: no cover — defensive: latest sma valid 진입 조건이 hysteresis loop iloc[-1] 포함 보장, recent_trends 항상 ≥1
            trend, volatility = _classify_single(close, sma50, sma200, vix, bb_width, thresholds)
    else:
        trend, volatility = _classify_single(close, sma50, sma200, vix, bb_width, thresholds)

    base_regime = f"{trend}_{volatility}_vol"
    sma_diff_pct = (sma50 - sma200) / sma200 * 100 if sma200 > 0 else 0

    # ── 특수 레짐 감지 (우선순위: euphoria > stagflation > recovery > sector_rotation) ──
    special_regime = None
    if _detect_euphoria(vix, fear_greed):
        special_regime = "euphoria"
    elif _detect_stagflation(db_path, date):
        special_regime = "stagflation"
    elif _detect_recovery(spy_df):
        special_regime = "recovery"
    elif _detect_sector_rotation(db_path, date):
        special_regime = "sector_rotation"

    # ── 이벤트 기반 special regime 보강 (#142 Phase B) ──
    # 기존 detect가 감지 못한 경우, 강한 이벤트가 있으면 promotion
    if special_regime is None:
        try:
            from nuri.quant.regime.event_score import compute_event_score

            es = compute_event_score(date=date, db_path=db_path)
            if es.event_count >= 3 and abs(es.score) >= 10:
                hint = es.regime_hint
                if hint == "recovery" and trend != "bear":
                    special_regime = "recovery"
                elif hint == "stagflation":
                    special_regime = "stagflation"
                elif hint == "bear_high_vol" and es.score <= -15:
                    # 극단적 악재만 bear 전환 (약한 악재는 base regime 유지)
                    pass  # base regime 유지, 향후 확장
                elif hint == "sector_rotation":
                    special_regime = "sector_rotation"
        except Exception:
            pass  # event_score 실패 시 기존 로직으로 fallback

    regime = special_regime if special_regime else base_regime

    # ── 신뢰도: 보조 지표 일치도 ──
    checks = []

    # 1. Fear & Greed
    if fear_greed is not None:
        if trend == "bull":
            checks.append(fear_greed > 40)
        elif trend == "bear":
            checks.append(fear_greed < 40)
        else:
            checks.append(25 <= fear_greed <= 75)

    # 2. RSI
    if rsi is not None:
        if trend == "bull":
            checks.append(rsi > 45)
        elif trend == "bear":
            checks.append(rsi < 55)
        else:
            checks.append(35 <= rsi <= 65)

    # 3. SMA50 기울기
    if trend == "bull":
        checks.append(sma50_slope > 0)
    elif trend == "bear":
        checks.append(sma50_slope < 0)
    else:
        checks.append(abs(sma50_slope) < thresholds["sideways_pct"])

    # 4. VIX-BB Width 교차 검증
    if vix is not None:
        vix_th = thresholds["vix_bear_threshold"] if trend == "bear" else thresholds["vix_threshold"]
        vix_says_high = vix >= vix_th
        bb_says_high = bb_width >= thresholds["bb_width_threshold"]
        checks.append(vix_says_high == bb_says_high)

    confidence = sum(checks) / len(checks) if checks else 0.5

    return RegimeState(
        date=spy_df["date"].iloc[-1],
        trend=trend,
        volatility=volatility,
        regime=regime,
        confidence=round(confidence, 2),
        details={
            "spy_close": round(float(close), 2),
            "sma50": round(float(sma50), 2),
            "sma200": round(float(sma200), 2),
            "sma_diff_pct": round(sma_diff_pct, 2),
            "vix": round(vix, 2) if vix else None,
            "fear_greed": round(fear_greed, 1) if fear_greed else None,
            "rsi": round(rsi, 1) if rsi else None,
            "bb_width": round(bb_width, 2),
            "thresholds": thresholds,
            "base_regime": base_regime,
            "special_regime": special_regime,
        },
    )


def classify_regime_history(
    start_date: str | None = None,
    end_date: str | None = None,
    db_path=None,
) -> list[RegimeState]:
    """기간별 레짐 이력 (월말 샘플링)."""
    date_filter = ""
    if start_date:
        date_filter += f" AND date >= '{start_date}'"
    if end_date:
        date_filter += f" AND date <= '{end_date}'"

    dates = query(
        f"SELECT DISTINCT date FROM prices WHERE ticker = ? {date_filter} ORDER BY date",
        (MARKET_TICKER,),
        db_path=db_path,
    )
    if not dates:
        return []

    all_dates = [d["date"] for d in dates]

    # 월말 날짜 추출
    seen_months = set()
    monthly_dates = []
    for d in reversed(all_dates):
        month = d[:7]
        if month not in seen_months:
            seen_months.add(month)
            monthly_dates.append(d)
    monthly_dates.reverse()

    history = []
    for d in monthly_dates:
        state = classify_regime(date=d, db_path=db_path)
        if state:
            history.append(state)

    return history


# ═══════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════


def print_regime(state: RegimeState | None) -> None:
    if state is None:
        print("레짐 분류 불가 (데이터 부족)")
        return

    trend_label = {"bull": "BULL", "bear": "BEAR", "sideways": "SIDEWAYS"}
    vol_label = {"high": "HIGH VOL", "low": "LOW VOL"}
    special_label = {
        "euphoria": "EUPHORIA",
        "stagflation": "STAGFLATION",
        "recovery": "RECOVERY",
        "sector_rotation": "SECTOR ROTATION",
    }
    d = state.details
    th = d.get("thresholds", {})
    special = d.get("special_regime")

    print(f"\n{'=' * 60}")
    if special:
        print(
            f"  Market Regime: {special_label.get(special, special.upper())} "
            f"(base: {trend_label[state.trend]} + {vol_label[state.volatility]})"
        )
    else:
        print(f"  Market Regime: {trend_label[state.trend]} + {vol_label[state.volatility]}")
    print(f"  ({state.regime})  Confidence: {state.confidence:.0%}")
    print(f"{'=' * 60}")
    print(f"  Date:       {state.date}")
    print(f"  SPY:        ${d['spy_close']:,.2f}")
    print(f"  SMA50:      ${d['sma50']:,.2f}")
    print(f"  SMA200:     ${d['sma200']:,.2f}")
    print(f"  SMA Gap:    {d['sma_diff_pct']:+.1f}%")
    if d.get("vix") is not None:
        print(f"  VIX:        {d['vix']:.1f}")
    if d.get("fear_greed") is not None:
        print(f"  Fear&Greed: {d['fear_greed']:.0f}")
    if d.get("rsi") is not None:
        print(f"  RSI:        {d['rsi']:.1f}")
    if th:
        print(f"  --- Dynamic Thresholds (from {LOOKBACK_WINDOW}d history) ---")
        print(f"  VIX th:     {th.get('vix_threshold', '?')} / bear: {th.get('vix_bear_threshold', '?')}")
        print(f"  Sideways:   ±{th.get('sideways_pct', '?')}%")
        print(f"  BB Width:   {th.get('bb_width_threshold', '?')}")
    print()


def print_history(history: list[RegimeState]) -> None:
    if not history:
        print("레짐 이력 없음")
        return

    print(f"\n{'=' * 70}")
    print(f"  Market Regime History ({len(history)} months)")
    print(f"{'=' * 70}")
    print(f"  {'Date':<12} {'Regime':<22} {'Conf':>5} {'SPY':>10} {'VIX':>6} {'F&G':>5}")
    print(f"  {'-' * 62}")

    for s in history:
        d = s.details
        vix = f"{d['vix']:.0f}" if d.get("vix") else "—"
        fg = f"{d['fear_greed']:.0f}" if d.get("fear_greed") else "—"
        print(f"  {s.date:<12} {s.regime:<22} {s.confidence:>4.0%} ${d['spy_close']:>8,.2f} {vix:>6} {fg:>5}")
    print()


def main(argv: list[str] | None = None) -> int:
    """CLI: 레짐 분류 (단일 또는 history). --history 시 CSV 저장."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Nuri-Quant 시장 레짐 분류기")
    parser.add_argument("--history", action="store_true", help="레짐 이력 출력")
    parser.add_argument("--start", help="시작일 (YYYY-MM-DD)")
    parser.add_argument("--end", help="종료일 (YYYY-MM-DD)")
    args = parser.parse_args(argv)

    if args.history:
        history = classify_regime_history(start_date=args.start, end_date=args.end)
        print_history(history)

        if history:
            from nuri.core.timezone import today_kst

            today = today_kst()
            output_dir = REPORT_DIR / today
            output_dir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame([asdict(s) for s in history]).to_csv(output_dir / "regime_history.csv", index=False)
    else:
        state = classify_regime()
        print_regime(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
