"""tests/quant 픽스처가 전역 난수 상태와 무관하게 같은 데이터를 만드는지 잠근다.

`bull_market` 이 시드 없는 `np.random.normal` 을 써서 전역 시드 20,000개 중 32개에서 변동성이 "high" 로
뒤집혔고, `test_bull_regime_detection` 이 간헐적으로 실패했다. 511 은 그 32개 중 첫 시드다.
"""

import numpy as np
import pytest

from nuri.core.db import init_db, query
from tests.quant import conftest as fixtures

FLAKY_GLOBAL_SEED = 511

BUILDERS = {
    "bull_market": fixtures._build_bull_market,
    "bear_market": fixtures._build_bear_market,
    "euphoria_market": fixtures._build_euphoria_market,
    "recovery_market": fixtures._build_recovery_market,
    "factor_data": fixtures._build_factor_data,
    "long_prices": fixtures._build_long_prices,
    "full_db": fixtures._build_full_db,
    "volume_spike_prices": fixtures._build_volume_spike_prices,
}


@pytest.fixture(autouse=True)
def _restore_global_rng():
    """이 파일이 바꾸는 전역 난수 상태를 다른 테스트로 흘리지 않는다."""
    state = np.random.get_state()
    yield
    np.random.set_state(state)


def _build(name, global_seed, tmp_path):
    path = tmp_path / f"{name}_{global_seed}.db"
    init_db(path)
    np.random.seed(global_seed)
    BUILDERS[name](path)
    return path


def _values(path):
    # 날짜는 뺀다 — `today_kst()` 기준이라 두 빌드 사이에 자정이 지나면 달라진다.
    prices = query(
        "SELECT ticker, open, high, low, close, volume, adj_close FROM prices ORDER BY ticker, date", db_path=path
    )
    signals = query("SELECT ticker, rsi_14, macd FROM signals ORDER BY ticker, date", db_path=path)
    return [tuple(r.values()) for r in prices], [tuple(r.values()) for r in signals]


@pytest.mark.parametrize("name", BUILDERS)
def test_fixture_ignores_global_seed(name, tmp_path):
    first = _values(_build(name, 0, tmp_path))
    second = _values(_build(name, FLAKY_GLOBAL_SEED, tmp_path))
    assert first[0]
    assert first == second


@pytest.mark.parametrize("name", BUILDERS)
def test_fixture_leaves_global_rng_untouched(name, tmp_path):
    _build(name, FLAKY_GLOBAL_SEED, tmp_path)
    drawn = np.random.random(4)
    np.random.seed(FLAKY_GLOBAL_SEED)
    np.testing.assert_array_equal(drawn, np.random.random(4))


@pytest.mark.parametrize(
    ("name", "regime"),
    [
        ("bull_market", "bull_low_vol"),
        ("bear_market", "bear_high_vol"),
        ("euphoria_market", "euphoria"),
        # 이름과 달리 `_detect_recovery` 조건에는 닿지 않는다. 여기서는 값이 고정된다는 것만 잠근다.
        ("recovery_market", "bull_high_vol"),
    ],
)
def test_market_fixture_regime_is_fixed(name, regime, tmp_path):
    from nuri.quant.regime.classifier import classify_regime

    for seed in (0, FLAKY_GLOBAL_SEED):
        state = classify_regime(db_path=_build(name, seed, tmp_path))
        assert state is not None
        assert state.regime == regime
