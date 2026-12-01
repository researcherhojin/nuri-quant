"""금융 가격의 수익률과 보유자산의 USD 평가액."""

import math

from nuri.core.fx import is_krw_holding


def price_return(entry: float | None, exit_price: float | None, action: str = "BUY") -> float | None:
    """유효한 양의 가격에서 방향을 반영한 소수 수익률을 계산한다."""
    if not isinstance(entry, (float, int)) or not isinstance(exit_price, (float, int)):
        return None
    if entry <= 0 or exit_price <= 0 or action not in ("BUY", "SELL"):
        return None
    change = (exit_price - entry) / entry
    if not math.isfinite(change):
        return None
    return -change if action == "SELL" else change


def excess_return(realized: float | None, benchmark: float | None) -> float | None:
    """동일한 방향과 기간으로 측정한 두 소수 수익률의 차이."""
    if not isinstance(realized, (float, int)) or not isinstance(benchmark, (float, int)):
        return None
    difference = realized - benchmark
    return difference if math.isfinite(difference) else None


def holding_value_usd(ticker, currency, quantity, price, rate: float | None) -> float | None:
    """가격/수량/환율 부재는 미상이다. 원가 대체 여부는 호출자가 명시한다."""
    if quantity is None or price is None:
        return None
    try:
        quantity, price = float(quantity), float(price)
        if not math.isfinite(quantity) or quantity < 0:
            return None
        if quantity == 0:
            return 0.0
        if not math.isfinite(price) or price <= 0:
            return None
        value = quantity * price
        rate = float(rate) if rate is not None else None
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if is_krw_holding(ticker, currency):
        if rate is None or not math.isfinite(rate) or rate <= 0:
            return None
        return value / rate
    if str(currency or "USD").upper() != "USD":
        return None
    return value
