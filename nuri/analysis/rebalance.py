"""
리밸런싱 제안 — Riskfolio-Lib 기반 포트폴리오 최적화.

최적화 방법:
- MVO (Mean-Variance Optimization): 샤프비율 최대화
- Risk Parity: 리스크 균등 배분

투자규칙 제약조건:
- 단일 종목 ≤ 15%
- 섹터 ≤ 35%
- 레버리지 ETF 매수 금지

사용법:
    python -m nuri.analysis.rebalance
    python -m nuri.analysis.rebalance --method rp   # Risk Parity
"""

import argparse
import logging

import pandas as pd
import riskfolio as rp

from nuri.analysis.portfolio_returns import daily_usd_returns
from nuri.core.db import query, query_df
from nuri.core.fx import is_krw_holding, latest_usd_krw_value
from nuri.core.timezone import today_kst
from nuri.core.valuation import holding_value_usd

logger = logging.getLogger(__name__)

from nuri.core.rules import LEVERAGE_ETFS, MAX_SECTOR_EXPOSURE, MAX_SINGLE_POSITION


def analyze_rebalance(method: str = "mvo", db_path=None) -> pd.DataFrame:
    """Riskfolio-Lib 기반 최적 비중 계산 + 현재 비중 비교."""
    prices = query_df(
        "SELECT ticker, date, close FROM prices WHERE date <= ? ORDER BY date", (today_kst(),), db_path=db_path
    )
    if prices.empty:
        return pd.DataFrame()

    holdings = query_df(
        """SELECT ticker, SUM(quantity) AS total_qty, sector, currency
           FROM portfolio WHERE quantity > 0 GROUP BY ticker, currency""",
        db_path=db_path,
    )
    if holdings.empty:
        return pd.DataFrame()

    krw_tickers = {row.ticker for _, row in holdings.iterrows() if is_krw_holding(row.ticker, row.get("currency"))}
    usd_krw = latest_usd_krw_value(db_path=db_path) if krw_tickers else None
    current_values = {}
    prices_usd = {}
    sectors = {}
    for _, row in holdings.iterrows():
        ticker = row["ticker"]
        currency = row.get("currency")
        if (ticker in krw_tickers) != is_krw_holding(ticker, currency):
            logger.warning("보유 종목의 가격 통화 불일치")
            return pd.DataFrame()
        latest = query(
            "SELECT close FROM prices WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 1",
            (ticker, today_kst()),
            db_path=db_path,
        )
        quantity = row["total_qty"]
        value = holding_value_usd(ticker, currency, quantity, latest[0]["close"] if latest else None, usd_krw)
        if value is None or value == 0:
            logger.warning("보유 종목의 USD 평가 불가")
            return pd.DataFrame()
        current_values[ticker] = current_values.get(ticker, 0) + value
        prices_usd[ticker] = value / quantity
        sectors[ticker] = row["sector"] or "Unknown"

    returns = daily_usd_returns(prices, current_values, krw_tickers, db_path=db_path)
    if len(returns) < 10:
        logger.warning("수익률 데이터 부족")
        return pd.DataFrame()

    total = sum(current_values.values())
    if total == 0:
        return pd.DataFrame()

    current_weights = {t: v / total for t, v in current_values.items()}

    # Riskfolio 포트폴리오
    common_tickers = sorted(set(returns.columns) & set(current_weights.keys()))
    # 레버리지 ETF 는 스윙 전용 — 장기 리밸런스 최적화 유니버스에서 제외해 목표 비중을
    # 0% 로 강제한다 (#758). 보유 중인 레버리지 ETF 는 아래 결과 루프에서 w.index 에
    # 없으므로 optimal_weight=0 + 'SELL (레버리지)' 로 표시된다.
    opt_tickers = [t for t in common_tickers if t not in LEVERAGE_ETFS]
    port = rp.Portfolio(returns=returns[opt_tickers])
    port.assets_stats(method_mu="hist", method_cov="hist")

    # 제약조건: 단일 종목 ≤ 15%
    port.upperlng = MAX_SINGLE_POSITION

    # 최적화 실행
    if method == "rp":
        # Risk Parity
        w = port.rp_optimization(model="Classic", rm="MV")
    else:
        # MVO (최대 Sharpe)
        w = port.optimization(model="Classic", rm="MV", obj="Sharpe")

    if w is None or w.empty:
        logger.warning("최적화 실패")
        return pd.DataFrame()

    # 결과 조합
    results = []
    for ticker in common_tickers:
        opt_weight = float(w.loc[ticker, "weights"]) if ticker in w.index else 0
        cur_weight = current_weights.get(ticker, 0)
        drift = cur_weight - opt_weight

        # 매매 제안
        trade_value = (opt_weight - cur_weight) * total
        action = "HOLD"
        if ticker in LEVERAGE_ETFS:
            action = "SELL (레버리지)"
        elif trade_value < -100:
            action = "SELL"
        elif trade_value > 100:
            action = "BUY"

        results.append(
            {
                "ticker": ticker,
                "sector": sectors.get(ticker, ""),
                "current_weight": round(cur_weight * 100, 2),
                "optimal_weight": round(opt_weight * 100, 2),
                "drift": round(drift * 100, 2),
                "value_usd": current_values[ticker],
                "trade_value_usd": round(trade_value, 0),
                "trade_shares": round(trade_value / prices_usd[ticker], 1),
                "action": action,
            }
        )

    df = pd.DataFrame(results).sort_values("drift", key=abs, ascending=False)
    df.attrs["method"] = "Risk Parity" if method == "rp" else "Mean-Variance (Max Sharpe)"
    return df


def print_rebalance(df: pd.DataFrame) -> None:
    """리밸런싱 제안 출력."""
    if df.empty:
        print("리밸런싱 데이터가 없습니다.")
        return

    method = df.attrs.get("method", "MVO")
    actionable = df[df["action"] != "HOLD"]

    print(f"\n{'=' * 65}")
    print(f"  리밸런싱 제안 — {method} (Riskfolio-Lib)")
    print(f"  제약: 단일종목 ≤{MAX_SINGLE_POSITION * 100:.0f}%, 섹터 ≤{MAX_SECTOR_EXPOSURE * 100:.0f}%")
    print(f"{'=' * 65}")

    if actionable.empty:
        print("  ✅ 리밸런싱 불필요")
    else:
        print(f"\n  {'Ticker':<12} {'현재%':>8} {'최적%':>8} {'차이%':>8} {'제안':>12}")
        print(f"  {'-' * 52}")
        for _, row in actionable.iterrows():
            print(
                f"  {row['ticker']:<12} {row['current_weight']:>7.1f}% "
                f"{row['optimal_weight']:>7.1f}% {row['drift']:>+7.1f}% "
                f"{row['action']:>12}"
            )
    print()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: 리밸런싱 제안 (mvo / rp)."""
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--method",
        choices=["mvo", "rp"],
        default="rp",
        help="최적화 방법: rp(리스크 패리티, 시스템 기본 경로 — STRATEGY §3.10) 또는 mvo(샤프 최대화, 명시 선택만, #1645)",
    )
    args = parser.parse_args(argv)

    df = analyze_rebalance(method=args.method)
    print_rebalance(df)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
