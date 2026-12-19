import numpy as np
import pytest

from scripts.mine_btc_factors import features, net_return, ranks


def test_cost_on_transitions_and_final_exit() -> None:
    held = np.array([1.0, 1.0, 0.0, 1.0])
    returns = np.array([0.1, -0.05, -0.5, 0.03])
    round_trip = (0.999 * 0.9995) / (1.001 * 1.0005)
    assert net_return(held, returns) == pytest.approx(1.1 * 0.95 * 1.03 * round_trip**2 - 1)


def test_factor_windows_and_tied_ranks() -> None:
    close = np.arange(10.0, 35.0)
    bars = np.column_stack((close - 1, close + 1, close - 2, close, np.ones(25), close))
    momentum, reversal, discount, _, wick, signed = features(bars)
    assert momentum == pytest.approx(34 / 10 - 1)
    assert reversal == pytest.approx(1 - 34 / 28)
    assert discount == pytest.approx(22.5 / 34 - 1)
    assert wick == pytest.approx(1 / 3)
    assert signed == 1
    np.testing.assert_equal(ranks(np.array([4.0, 1.0, 4.0])), [2.5, 1.0, 2.5])
