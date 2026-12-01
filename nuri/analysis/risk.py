# pyright: reportAttributeAccessIssue=false
"""
리스크 분석 — Riskfolio-Lib 기반.

(pandas Series[Timestamp].sum stub mismatch — runtime: numeric Series, 정상.)

VaR, CVaR, Sharpe, Sortino, Max Drawdown 등을 Riskfolio-Lib으로 계산.
투자규칙 제약조건 (portfolio_stop -10%, stop_loss -20%) 검증.

사용법:
    python -m nuri.analysis.risk
"""

import logging

import numpy as np
import pandas as pd

from nuri.analysis.portfolio_returns import daily_usd_returns
from nuri.core.db import query, query_df
from nuri.core.fx import is_krw_holding, latest_usd_krw_value
from nuri.core.rules import PORTFOLIO_STOP, STOCK_STOP_LOSS, get_stop_loss_for_account
from nuri.core.timezone import today_kst
from nuri.core.valuation import holding_value_usd

logger = logging.getLogger(__name__)
TRADING_DAYS = 252


def _get_portfolio_returns(db_path=None) -> tuple[pd.DataFrame, dict]:
    """포트폴리오 수익률 데이터 + 비중 계산."""
    holdings = query_df(
        """
        SELECT ticker, SUM(quantity) as total_qty, currency
        FROM portfolio WHERE quantity > 0 GROUP BY ticker, currency
    """,
        db_path=db_path,
    )
    if holdings.empty:
        return pd.DataFrame(), {}

    krw_tickers = {row.ticker for _, row in holdings.iterrows() if is_krw_holding(row.ticker, row.get("currency"))}
    usd_krw = latest_usd_krw_value(db_path=db_path) if krw_tickers else None
    values = {}
    for _, row in holdings.iterrows():
        ticker = row["ticker"]
        currency = row.get("currency")
        if (ticker in krw_tickers) != is_krw_holding(ticker, currency):
            return pd.DataFrame(), {}
        latest = query(
            "SELECT close FROM prices WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 1",
            (ticker, today_kst()),
            db_path=db_path,
        )
        value = holding_value_usd(ticker, currency, row["total_qty"], latest[0]["close"] if latest else None, usd_krw)
        if value is None:
            return pd.DataFrame(), {}
        values[ticker] = values.get(ticker, 0) + value

    total = sum(values.values())
    if total == 0:
        return pd.DataFrame(), {}

    weights = {t: v / total for t, v in values.items()}

    # 일간 수익률
    prices = query_df(
        "SELECT ticker, date, close FROM prices WHERE date <= ? ORDER BY date", (today_kst(),), db_path=db_path
    )
    returns = daily_usd_returns(prices, weights, krw_tickers, benchmark="VOO", db_path=db_path)

    return returns, weights


def analyze_risk(db_path=None) -> dict:
    """Riskfolio-Lib 기반 포트폴리오 리스크 분석.

    `db_path` 는 선택이다 — 기존 호출자 5곳은 인자 없이 부른다. 받아야 하는
    이유는 `nuri/llm/report.py::gather_context` 다: 거기서 다른 10개 섹션에는
    db_path 를 제대로 넘기면서 이 한 줄만 빠져, 테스트가 격리해도 이 경로만
    기본 DB 로 샜다 (#1051).
    """
    returns, weights = _get_portfolio_returns(db_path=db_path)
    # 종목별 손절선 체크 (계좌별 전략 한도 반영 — rebalance_advisor 와 일치)
    stop_loss_alerts = []
    holdings = query_df("SELECT ticker, avg_price, account FROM portfolio WHERE quantity > 0", db_path=db_path)
    has_account = "account" in holdings.columns
    for _, row in holdings.iterrows():
        ticker = row["ticker"]
        account = row["account"] if has_account else None
        stop_limit = get_stop_loss_for_account(account) if account else STOCK_STOP_LOSS
        latest = query(
            "SELECT close FROM prices WHERE ticker = ? AND date <= ? ORDER BY date DESC LIMIT 1",
            (ticker, today_kst()),
            db_path=db_path,
        )
        if not latest:
            continue
        close = pd.to_numeric(latest[0]["close"], errors="coerce")
        cost = pd.to_numeric(row["avg_price"], errors="coerce")
        if np.isfinite(close) and close > 0 and np.isfinite(cost) and cost > 0:
            pnl_pct = (close - cost) / cost * 100
            if pnl_pct <= stop_limit:
                stop_loss_alerts.append({"ticker": ticker, "pnl_pct": round(pnl_pct, 1), "stop_limit_pct": stop_limit})

    stop_loss_alerts.sort(key=lambda a: (a["pnl_pct"], a["ticker"]))

    if returns.empty or not weights:
        if holdings.empty:
            return {}
        return {
            "status": "NOT_MEASURABLE",
            "reason": "포트폴리오 위험 측정 불가 (보유 종목 가격·환율 또는 수익률 이력 부족)",
            "portfolio_stop_triggered": None,
            "stop_loss_alerts": stop_loss_alerts,
        }

    # 포트폴리오 일간 수익률 (가중 합)
    w_series = pd.Series(weights)
    common = list(set(w_series.index) & set(returns.columns))
    w = w_series[common]
    w = w / w.sum()
    port_returns = (returns[common] * w).sum(axis=1)

    # 리스크프리 레이트
    rf_rows = query(
        "SELECT value FROM macro WHERE indicator = 'fed_funds_rate' ORDER BY date DESC LIMIT 1",
        db_path=db_path,
    )
    rf_annual = rf_rows[0]["value"] / 100 if rf_rows else 0.05

    # 연환산 수익률/변동성
    annual_return = port_returns.mean() * TRADING_DAYS
    annual_std = port_returns.std() * np.sqrt(TRADING_DAYS)

    # VaR / CVaR (95%, Riskfolio 방식)
    var_95 = np.percentile(port_returns, 5) * 100
    var_99 = np.percentile(port_returns, 1) * 100
    cvar_95 = port_returns[port_returns <= np.percentile(port_returns, 5)].mean() * 100

    # Sharpe / Sortino
    sharpe = (annual_return - rf_annual) / annual_std if annual_std > 0 else 0
    downside = port_returns[port_returns < 0]
    downside_std = downside.std() * np.sqrt(TRADING_DAYS)
    sortino = (annual_return - rf_annual) / downside_std if downside_std > 0 else None

    # Max Drawdown
    cumulative = (1 + port_returns).cumprod()
    rolling_max = cumulative.cummax().clip(lower=1.0)
    relative_nav = cumulative / rolling_max
    drawdown = relative_nav - 1
    max_drawdown = drawdown.min() * 100

    # Beta (vs VOO)
    beta = 0.0
    if "VOO" in returns.columns:
        cov = port_returns.cov(returns["VOO"])
        var_market = returns["VOO"].var()
        beta = cov / var_market if var_market > 0 else 0

    return {
        "annual_return_pct": round(annual_return * 100, 2),
        "annual_volatility_pct": round(annual_std * 100, 2) if np.isfinite(annual_std) else None,
        "var_95_daily_pct": round(var_95, 2),
        "var_99_daily_pct": round(var_99, 2),
        "cvar_95_daily_pct": round(cvar_95, 2),
        "sharpe_ratio": round(sharpe, 2),
        "sortino_ratio": round(sortino, 2) if sortino is not None else None,
        "max_drawdown_pct": round(max_drawdown, 2),
        "current_drawdown_pct": round(drawdown.iloc[-1] * 100, 2) if len(drawdown) > 0 else 0,
        "beta": round(beta, 2),
        "portfolio_stop_triggered": bool(relative_nav.min() <= 1 + PORTFOLIO_STOP / 100),
        "stop_loss_alerts": stop_loss_alerts,
    }


def print_risk(metrics: dict) -> None:
    """리스크 지표 출력."""
    if not metrics:
        print("리스크 데이터가 없습니다.")
        return

    print(f"\n{'=' * 50}")
    print("  리스크 지표 (Riskfolio-Lib)")
    print(f"{'=' * 50}")
    if metrics.get("status") == "NOT_MEASURABLE":
        print(metrics["reason"])
    else:
        print(f"  연환산 수익률:    {metrics['annual_return_pct']:>+8.2f}%")
        volatility = metrics["annual_volatility_pct"]
        print(f"  연환산 변동성:    {volatility:>8.2f}%" if volatility is not None else "  연환산 변동성:    측정 불가")
        print(f"  Sharpe Ratio:    {metrics['sharpe_ratio']:>8.2f}")
        sortino = metrics["sortino_ratio"]
        print(f"  Sortino Ratio:   {sortino:>8.2f}" if sortino is not None else "  Sortino Ratio:   측정 불가")
        print(f"  Beta (vs VOO):   {metrics['beta']:>8.2f}")
        print(f"  VaR 95% (일간):  {metrics['var_95_daily_pct']:>+8.2f}%")
        print(f"  CVaR 95% (일간): {metrics['cvar_95_daily_pct']:>+8.2f}%")
        print(f"  Max Drawdown:    {metrics['max_drawdown_pct']:>+8.2f}%")
        print(f"  현재 Drawdown:   {metrics['current_drawdown_pct']:>+8.2f}%")

        if metrics["portfolio_stop_triggered"]:
            print(f"\n  🚨 포트폴리오 스톱 발동! (Max DD {metrics['max_drawdown_pct']:.1f}% ≤ {PORTFOLIO_STOP}%)")

    alerts = metrics.get("stop_loss_alerts", [])
    if alerts:
        print("\n  🚨 손절선 도달 종목:")
        for a in alerts:
            limit = a.get("stop_limit_pct")
            label = f" (한도 {limit:g}%)" if limit is not None else ""
            print(f"    {a['ticker']}: {a['pnl_pct']:+.1f}%{label}")
    print()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: 리스크 메트릭 출력."""
    del argv  # 인자 없음
    logging.basicConfig(level=logging.INFO)
    metrics = analyze_risk()
    print_risk(metrics)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
