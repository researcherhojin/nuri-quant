"""
애널리스트 컨센서스 수집기 — yfinance ticker.info 기반.

목표가, 투자의견, 애널리스트 수를 수집. 한국 종목(.KS/.KQ)은 yfinance가 컨센서스
데이터를 제공하지 않으므로 자동 스킵.

이전 OpenBB equity.estimates.consensus는 openbb-core 버전 충돌(`OBBject_EquityInfo`
import error)로 모든 종목에서 0건 수집. yfinance Ticker.info의 다음 필드를 직접
사용하여 의존성 단순화 + 안정성 확보:
    recommendationKey, recommendationMean, numberOfAnalystOpinions,
    targetMeanPrice, targetMedianPrice, targetHighPrice, targetLowPrice,
    currentPrice

사용법:
    python -m nuri.collectors.estimates
"""

import logging
from typing import Any

import pandas as pd

from nuri.collectors.base import BaseCollector
from nuri.core.db import get_db, query
from nuri.core.ticker_names import is_kr_ticker

logger = logging.getLogger(__name__)


class EstimatesCollector(BaseCollector):
    """yfinance Ticker.info로 애널리스트 컨센서스 수집."""

    def __init__(self):
        super().__init__("estimates")

    def collect(self, source: str = "portfolio", **kwargs) -> list[dict]:
        """애널리스트 컨센서스 수집 (US 종목만). source='universe' 시 S&P500 전체 (#272)."""
        import logging as _logging

        import yfinance as yf
        from tqdm import tqdm

        tickers = self._get_tickers(source=source)
        if not tickers:
            self.logger.warning("수집할 종목이 없습니다")
            return []

        # yfinance는 한국 종목(.KS/.KQ) 컨센서스 데이터 미제공 — 스킵
        us_tickers = [t for t in tickers if not is_kr_ticker(t.strip().upper())]
        if not us_tickers:
            self.logger.warning("US 종목이 없습니다 (yfinance 컨센서스는 .KS/.KQ 미지원)")
            return []

        # MAX_FAILURE_RATE 가드 활성화 — yfinance consensus 1 record/ticker. KR 제외 후
        # us_tickers 수와 결과 list 길이 직접 비교 가능 → asymmetric save 차단.
        self._expected_count = len(us_tickers)

        self.logger.info(f"애널리스트 컨센서스 수집: {len(us_tickers)}종목 (source={source})")
        from nuri.core.timezone import today_kst

        today = today_kst()
        results = []
        skipped: list[str] = []
        failed: list[str] = []

        # universe 모드: yfinance 노이즈 억제
        _yf_logger = _logging.getLogger("yfinance")
        _orig_level = _yf_logger.level
        if source != "portfolio":
            _yf_logger.setLevel(_logging.CRITICAL)

        # Parallel yfinance fetch — 10 concurrent OK
        import concurrent.futures

        def _fetch_one(ticker: str) -> tuple[str, dict | None, str]:
            try:
                info = yf.Ticker(ticker).info
                if not info or "regularMarketPrice" not in info:
                    return ticker, None, "skipped"
                num_analysts = _safe_int(info.get("numberOfAnalystOpinions"))
                target_mean = _safe_float(info.get("targetMeanPrice"))
                if not num_analysts and not target_mean:
                    return ticker, None, "skipped"
                record = {
                    "ticker": ticker,
                    "date": today,
                    "recommendation": info.get("recommendationKey"),
                    "target_high": _safe_float(info.get("targetHighPrice")),
                    "target_low": _safe_float(info.get("targetLowPrice")),
                    "target_mean": target_mean,
                    "target_median": _safe_float(info.get("targetMedianPrice")),
                    "num_analysts": num_analysts,
                    "current_price": _safe_float(info.get("currentPrice") or info.get("regularMarketPrice")),
                }
                return ticker, record, "ok"
            except Exception:
                return ticker, None, "failed"

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            futures = {ex.submit(_fetch_one, t): t for t in us_tickers}
            iterator = tqdm(
                concurrent.futures.as_completed(futures),
                total=len(us_tickers),
                desc=f"  estimates [{source}]",
                unit="tk",
                disable=len(us_tickers) < 20,
            )
            for fut in iterator:
                ticker, record, status = fut.result()
                if status == "ok":
                    results.append(record)
                elif status == "skipped":
                    skipped.append(ticker)
                else:
                    failed.append(ticker)

        # 노이즈 억제 해제
        _yf_logger.setLevel(_orig_level)

        if len(us_tickers) >= 20:
            sample = ", ".join(failed[:5]) + (f" 외 {len(failed) - 5}개" if len(failed) > 5 else "")
            self.logger.info(
                "📊 애널리스트 컨센서스: ✅ %d 성공 / ⚠️  %d 미제공 / ❌ %d 실패 (총 %d) — failed: %s",
                len(results),
                len(skipped),
                len(failed),
                len(us_tickers),
                sample or "없음",
            )

        return results

    def save(self, data: Any) -> int:
        if not data:
            return 0
        return _upsert_estimates(data)


def _safe_float(val) -> float | None:
    if val is not None and pd.notna(val):
        return float(val)
    return None


def _safe_int(val) -> int | None:
    if val is not None and pd.notna(val):
        return int(val)
    return None


def _upsert_estimates(records: list[dict]) -> int:
    if not records:
        return 0
    with get_db() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO estimates
               (ticker, date, recommendation, target_high, target_low,
                target_mean, target_median, num_analysts, current_price)
               VALUES (:ticker, :date, :recommendation, :target_high, :target_low,
                       :target_mean, :target_median, :num_analysts, :current_price)""",
            records,
        )
        return len(records)


def _parse_args(argv: list[str] | None = None):
    """argparse — unit-testable. argv=None 이면 sys.argv 사용."""
    import argparse

    parser = argparse.ArgumentParser(description="애널리스트 컨센서스 수집 (yfinance)")
    parser.add_argument(
        "--source",
        choices=["portfolio", "universe", "all"],
        default="portfolio",
        help="티커 범위: portfolio(default, 보유종목만) / universe(config/universe.yaml 전체) / all(union)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint — unit-testable via main(argv=[...])."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    args = _parse_args(argv)
    collector = EstimatesCollector()
    count = collector.run(source=args.source)

    rows = query(
        """SELECT ticker, recommendation, target_mean, target_median,
                  current_price, num_analysts
           FROM estimates ORDER BY ticker"""
    )
    if rows:
        print(f"\n{'=' * 75}")
        print(f"  애널리스트 컨센서스: {count}종목")
        print(f"{'=' * 75}")
        print(f"  {'Ticker':<12} {'의견':<12} {'목표가':>10} {'현재가':>10} {'괴리율':>8} {'인원':>5}")
        print(f"  {'-' * 60}")
        for r in rows:
            target = r["target_mean"] or r["target_median"]
            current = r["current_price"]
            if target and current and current > 0:
                gap = (target - current) / current * 100
                gap_str = f"{gap:+.1f}%"
            else:
                gap_str = "N/A"
            target_str = f"{target:,.0f}" if target else "N/A"
            current_str = f"{current:,.0f}" if current else "N/A"
            analysts = r["num_analysts"] or 0
            rec = r["recommendation"] or "N/A"
            print(f"  {r['ticker']:<12} {rec:<12} {target_str:>10} {current_str:>10} {gap_str:>8} {analysts:>5}")
        print()
    return count


if __name__ == "__main__":
    raise SystemExit(main())
