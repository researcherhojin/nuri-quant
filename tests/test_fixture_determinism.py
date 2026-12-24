"""Shared database fixtures are independent of NumPy's global RNG."""

import numpy as np
import pytest

from nuri.core.db import init_db, query
from tests.analysis import conftest as analysis
from tests.api import conftest as api
from tests.trading.agents import conftest as agents
from tests.trading.engine import conftest as engine
from tests.trading.recommend import conftest as recommend
from tests.trading.strategy import conftest as strategy
from tests.trading.swing import conftest as swing

BUILDERS = {
    "analysis.price_db": analysis._build_price_db,
    "analysis.market_db": analysis._build_market_db,
    "analysis.seed_prices_r22": analysis._build_seed_prices_r22,
    "api.seed_prices": api._build_seed_prices,
    "agents.agent_data": agents._build_agent_data,
    "agents.rich_db": agents._build_rich_db,
    "engine.populated_db": engine._build_populated_db,
    "recommend.full_db": recommend._build_full_db,
    "strategy.bull_data": strategy._build_bull_data,
    "strategy.rich_db": strategy._build_rich_db,
    "strategy.backtest_data": strategy._build_backtest_data,
    "swing.bull_data": swing._build_bull_data,
    "swing.rich_db": swing._build_rich_db,
}


def _values(path):
    # Sort by date but omit it from the comparison because some builders use today's date.
    prices = query(
        "SELECT ticker, open, high, low, close, volume, adj_close FROM prices ORDER BY ticker, date", db_path=path
    )
    signals = query("SELECT ticker, macd FROM signals ORDER BY ticker, date", db_path=path)
    macro = query("SELECT indicator, value FROM macro ORDER BY indicator, date", db_path=path)
    assert prices
    return prices, signals, macro


@pytest.mark.parametrize("name", BUILDERS)
def test_fixture_is_independent_of_global_rng(name, tmp_path):
    state = np.random.get_state()
    snapshots = []
    try:
        for seed in (0, 511):
            path = tmp_path / f"fixture_{seed}.db"
            init_db(path)
            np.random.seed(seed)
            BUILDERS[name](path)
            draws = np.random.random(4)
            np.random.seed(seed)
            np.testing.assert_array_equal(draws, np.random.random(4))
            snapshots.append(_values(path))
    finally:
        np.random.set_state(state)

    assert snapshots[0] == snapshots[1]
