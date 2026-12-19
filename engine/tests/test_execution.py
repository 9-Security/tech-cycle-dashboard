"""Offline accounting examples independent of provider data."""
import numpy as np
import pandas as pd
import pytest

from research.execution import execute, fill_factors
from tcd.backtest import simulate


def replay(w, r, policy="monthly", bps=0, gap=1):
    ones = np.ones(len(w))
    return execute(w, r, np.zeros(len(w)), (ones * gap, ones), policy, bps)


@pytest.mark.parametrize("policy", ["monthly", "reset", "on_change"])
def test_gap_belongs_to_old_position(policy):
    ret, trades = replay([0, 1, 0], [0, .32, .32], policy, gap=1.1)
    np.testing.assert_allclose(ret, [0, .2, .1])
    np.testing.assert_allclose(trades, [0, 1, 1])


def test_hold_through_drift_or_rebalance():
    w, r = [.5, .5, .5], [1, -.5, 0]
    held, no_trade = replay(w, r, "on_change", 50)
    np.testing.assert_allclose(held, [.5, -1/3, 0])
    np.testing.assert_array_equal(no_trade, 0)
    monthly, trades = replay(w, r)
    np.testing.assert_allclose(trades, [0, 1/6, 1/6])
    np.testing.assert_allclose(monthly, [.5, -.25, 0])
    np.testing.assert_array_equal(replay(w, r, "reset")[1], 0)


def test_cost_funded_by_portfolio_and_paid_once():
    ret, trades = replay([0, 1, .5], [0, .2, 0], bps=100)
    np.testing.assert_allclose(trades, [0, 1/1.01, .5/.995])
    np.testing.assert_allclose(1 + ret, [1, 1.2/1.01, 1 - .005/.995])


def test_zero_cost_reset_reproduces_lagged_control():
    w, r = [.2, .6, .3], [.1, -.2, .05]
    np.testing.assert_allclose(replay(w, r, "reset")[0], simulate(r, np.zeros(3), w, 0).ret)


def test_first_month_is_inherited_and_cash_compounds():
    ret, trades = execute([.25], [.2], [.02], ([1.1], [1.01]), "monthly", 100)
    np.testing.assert_allclose(ret, [.065])
    assert trades[0] == 0


def prices():
    idx = pd.to_datetime(["2023-12-29", "2024-01-02", "2024-01-31"])
    bars = pd.DataFrame(dict(open=[100, 55, 60], close=[100, 60, 65],
                             adjclose=[50, 60, 65]), index=idx)
    return bars, idx, idx[-1:], np.array([.3]), np.array([.01])


def test_first_session_adjustment_and_holiday():
    fills = fill_factors(*prices())
    np.testing.assert_allclose(fills["next_open"][0], [1.1])
    np.testing.assert_allclose(fills["next_close"][0], [1.2])
    assert 1 < fills["next_open"][1][0] < fills["next_close"][1][0]
    assert fills["next_close"][1][0] == pytest.approx(1.01 ** (4/33))


@pytest.mark.parametrize("problem", ["missing", "nan", "mismatch", "duplicate"])
def test_bad_bars_fail_closed(problem):
    bars, idx, *args = prices()
    if problem == "missing":
        bars = bars.drop(idx[1])
    elif problem == "nan":
        bars.loc[idx[1], "open"] = np.nan
    elif problem == "duplicate":
        bars = pd.concat([bars, bars.tail(1)])
    else:
        bars.loc[idx[-1], "adjclose"] = 64
    with pytest.raises(ValueError):
        fill_factors(bars, idx, *args)
