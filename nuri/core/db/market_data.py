"""Market data writes — prices, macro, signals, ARK, events, news, macro_events.

All upsert/insert helpers for external data feeds. Read paths (for analysis)
go through `query()` / `query_df()` at the facade root.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from .connection import get_db
from .discord_outbox_ops import stage_outbox

logger = logging.getLogger(__name__)

# 거부 로그·카드에 이름을 적는 최대 종목 수 — 피드 전체가 깨져도 #ops 카드 한 장에 들어가야 한다
_REJECT_SAMPLE = 5


def _impossible_price_mask(df: pd.DataFrame) -> np.ndarray:
    """시장에서 나올 수 없는 행 — `alerts/data_sanity.py` 의 전체 이력 SQL 과 같은 조건이다.

    O/H/L 의 0 은 거부하지 않는다: KIS 해외 현재가는 last 만 주어 O/H/L 이 0.0 이고(#1636),
    거래정지일 봉도 0 일 수 있다. 다만 high 만 0 이고 low 가 양수면 high < low 라 거부한다.
    결측(None · NaN · pd.NA)은 어느 조건에도 걸리지 않는다.
    close 가 [low, high] 밖인 행은 공급자 반올림으로도 생겨 여기서 막지 않는다.
    """
    # numpy 로 내려서 비교한다 — nullable dtype 은 비교 결과가 pd.NA 라 bool 마스크로 못 쓴다
    fields = ("open", "high", "low", "close")
    ohlc = [pd.to_numeric(df[k], errors="coerce").to_numpy(dtype=float, na_value=np.nan) for k in fields]
    o, h, low, c = ohlc
    invalid = np.isnan(ohlc) & df[list(fields)].notna().to_numpy().T
    for i, field in enumerate(fields):
        if not pd.api.types.is_numeric_dtype(df[field]):
            invalid[i] |= df[field].map(lambda v: isinstance(v, (bytes, bytearray, memoryview))).to_numpy(dtype=bool)
    return invalid.any(axis=0) | (c <= 0) | (o < 0) | (h < 0) | (low < 0) | (h < low) | np.isinf(ohlc).any(axis=0)


def _report_rejected_prices(bad: pd.DataFrame, source: Optional[str], db_path: Optional[Path]) -> None:
    """거부한 종목·날짜를 로그와 #ops 에 남긴다. 거부된 행은 DB 에 없어 data_sanity 가 볼 수 없다."""
    dates = bad["date"].astype(str).groupby(bad["ticker"]).agg(["nunique", "min", "max"])
    parts = [f"{t} {n}일 ({first}~{last})" for t, n, first, last in dates.itertuples(name=None)]
    detail = "; ".join(parts[:_REJECT_SAMPLE])
    if len(parts) > _REJECT_SAMPLE:
        detail += f" 외 {len(parts) - _REJECT_SAMPLE}종목"
    logger.error("불가능한 가격 — %d종목 배치 저장 거부 (source=%s): %s", len(parts), source, detail)
    try:
        stage_outbox(
            "ops",
            {
                "kind": "alert",
                "event": "price_batch_rejected",
                "summary": f"⚠️ 불가능한 가격 {len(parts)}종목 저장 거부 — {detail}",
            },
            priority="high",
            dedupe_key=f"price-reject:{source}:{','.join(str(t) for t in dates.index)}",
            dedupe_window_days=1,  # 장중 수집기가 반복 실행돼도 같은 종목 집합은 하루 한 번
            actor_name="upsert_prices",
            db_path=db_path,
        )
    except Exception:
        logger.exception("가격 거부 알림 stage 실패")  # 알림 실패가 정상 종목 저장을 막으면 안 된다


def upsert_prices(df: pd.DataFrame, db_path: Optional[Path] = None, source: Optional[str] = None) -> int:
    """가격 데이터 DataFrame upsert. close 가 NaN/None 인 반쪽 행은 쓰지 않는다 (#1480).

    `source` 는 이 행을 쓴 공급자다 (#1727) — DataFrame 에 `source` 컬럼이 있으면 행마다 그 값이
    이기고(KIS 수집기는 KIS 행과 yfinance 폴백 행을, KR 수집기는 pykrx 종목 행과 yfinance 지수 행을
    한 프레임에 섞는다), 그 값이 비었거나 컬럼이 없으면 인자 값을 쓴다.
    `INSERT OR REPLACE` 라 같은 (ticker, date) 를 다른 공급자가 덮으면 출처도 마지막 writer 로 바뀐다.

    불가능한 가격이 한 행이라도 있는 종목은 **이번 배치 전체**를 버린다 — 일부만 쓰면 조정 기준이
    다른 행이 기존 이력에 섞인다. 다른 종목은 그대로 쓴다. 반환값은 실제로 쓴 행 수다.
    """
    if df.empty:
        return 0
    bad = _impossible_price_mask(df)
    if bad.any():
        rejected = df.loc[bad]
        _report_rejected_prices(rejected, source, db_path)
        df = df.loc[~df["ticker"].isin(rejected["ticker"]).to_numpy()]
    # yfinance 는 미확정 세션을 가격 NaN + volume 만 채운 행으로 준다. INSERT OR REPLACE 라 그대로 쓰면
    # 정상 행까지 NULL 로 덮이고, 그 행 하나가 technical agent 의 지표 전체를 NaN 으로 만들었다 (#1479).
    df = df.loc[df["close"].notna().to_numpy()]  # close 는 필수 컬럼 — 아래 INSERT 도 :close 를 요구한다
    if df.empty:
        return 0
    if "source" not in df.columns:
        df = df.assign(source=source)
    elif source is not None:
        # concat 으로 섞인 프레임은 출처가 없는 쪽이 NaN 이다 — 그대로 쓰면 NULL 이 이전 출처까지 지운다
        df = df.assign(source=df["source"].where(df["source"].notna(), source))
    with get_db(db_path) as conn:
        rows = df.to_dict("records")
        conn.executemany(
            """INSERT OR REPLACE INTO prices (ticker, date, open, high, low, close, volume, adj_close, source)
               VALUES (:ticker, :date, :open, :high, :low, :close, :volume, :adj_close, :source)""",
            rows,
        )
        return len(rows)


def upsert_macro(records: list[dict], db_path: Optional[Path] = None) -> int:
    """매크로 지표 upsert."""
    if not records:
        return 0
    with get_db(db_path) as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO macro (indicator, date, value, source)
               VALUES (:indicator, :date, :value, :source)""",
            records,
        )
        return len(records)


def upsert_signals(df: pd.DataFrame, db_path: Optional[Path] = None) -> int:
    """기술적 지표 DataFrame upsert."""
    if df.empty:
        return 0
    with get_db(db_path) as conn:
        rows = df.to_dict("records")
        conn.executemany(
            """INSERT OR REPLACE INTO signals
               (ticker, date, rsi_14, macd, macd_signal, macd_hist,
                bb_upper, bb_middle, bb_lower, sma_20, sma_50, sma_200, ema_12, ema_26)
               VALUES (:ticker, :date, :rsi_14, :macd, :macd_signal, :macd_hist,
                       :bb_upper, :bb_middle, :bb_lower,
                       :sma_20, :sma_50, :sma_200, :ema_12, :ema_26)""",
            rows,
        )
        return len(rows)


def upsert_ark(records: list[dict], db_path: Optional[Path] = None) -> int:
    """ARK 매매 내역 upsert."""
    if not records:
        return 0
    with get_db(db_path) as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO ark (date, ticker, direction, shares, weight, fund)
               VALUES (:date, :ticker, :direction, :shares, :weight, :fund)""",
            records,
        )
        return len(records)


def insert_events(records: list[dict], db_path: Optional[Path] = None) -> int:
    """이벤트 추가 (중복 허용, additive)."""
    if not records:
        return 0
    with get_db(db_path) as conn:
        conn.executemany(
            """INSERT INTO events (date, event_type, ticker, description, importance)
               VALUES (:date, :event_type, :ticker, :description, :importance)""",
            records,
        )
        return len(records)


def upsert_news(records: list[dict], db_path: Optional[Path] = None) -> int:
    """뉴스 upsert (URL 기준 중복 제거). 반환값은 실제 신규 삽입 건수 (dedup 후).

    이전에는 `len(records)` 를 그대로 반환하여 URL UNIQUE 로 IGNORE 된 행도 카운트에
    포함됐다 (#351). `cursor.rowcount` 는 INSERT OR IGNORE 에서 실제 inserted 수만
    반환하므로 로그 "뉴스 N 건 수집" 이 DB 상태와 일치한다 (§2.4 Observability).
    """
    if not records:
        return 0
    with get_db(db_path) as conn:
        cur = conn.executemany(
            """INSERT OR IGNORE INTO news (ticker, date, title, url, source, sentiment)
               VALUES (:ticker, :date, :title, :url, :source, :sentiment)""",
            records,
        )
        return cur.rowcount


def upsert_macro_events(records: list[dict], db_path: Optional[Path] = None) -> int:
    """매크로 이벤트 upsert (URL 기준 중복 제거).

    레코드 키: published_at, source, query_keyword, headline, url,
              category, sentiment, confidence, regime_hint, raw_json,
              classification_method (optional)
    URL이 이미 존재하면 INSERT OR IGNORE로 스킵.
    """
    if not records:
        return 0
    # classification_method가 없는 레코드 호환 처리
    for r in records:
        r.setdefault("classification_method", None)
    with get_db(db_path) as conn:
        cursor = conn.executemany(
            """INSERT OR IGNORE INTO macro_events
               (published_at, source, query_keyword, headline, url,
                category, sentiment, confidence, regime_hint, raw_json,
                classification_method)
               VALUES (:published_at, :source, :query_keyword, :headline, :url,
                       :category, :sentiment, :confidence, :regime_hint, :raw_json,
                       :classification_method)""",
            records,
        )
        return cursor.rowcount if cursor.rowcount >= 0 else len(records)
