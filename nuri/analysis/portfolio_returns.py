"""포트폴리오 리스크·최적화의 USD 일별 수익률."""

import numpy as np
import pandas as pd

from nuri.core.db import query_df
from nuri.core.timezone import today_kst


def daily_usd_returns(prices, tickers, krw_tickers, *, benchmark=None, db_path=None) -> pd.DataFrame:
    """각 가격 날짜에 알려진 USD/KRW로 평가한다. 최초 환율 이전 값은 미측정이다."""
    if prices.empty:
        return pd.DataFrame()
    symbols = set(tickers)
    selected = prices.loc[prices["ticker"].isin(symbols | {benchmark})].copy()
    selected["close"] = pd.to_numeric(selected["close"], errors="coerce")
    invalid = ~np.isfinite(selected["close"]) | (selected["close"] <= 0)
    if (invalid & selected["ticker"].isin(symbols)).any():
        return pd.DataFrame()
    selected = selected[~invalid]
    panel = selected.pivot_table(index="date", columns="ticker", values="close").sort_index().ffill()
    if panel.empty or not symbols.issubset(panel.columns):
        return pd.DataFrame()
    if krw_tickers:
        fx = query_df(
            "SELECT date, value FROM macro WHERE indicator='usd_krw' AND date <= ? ORDER BY date",
            (today_kst(),),
            db_path=db_path,
        )
        if fx.empty:
            return pd.DataFrame()
        rates = pd.to_numeric(fx.set_index("date")["value"], errors="coerce").reindex(panel.index, method="ffill")
        rates = rates.where(np.isfinite(rates) & (rates > 0))
        panel[sorted(krw_tickers)] = panel[sorted(krw_tickers)].div(rates, axis=0)
    return panel.pct_change(fill_method=None).dropna(subset=list(symbols))
