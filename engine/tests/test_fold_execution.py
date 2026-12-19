"""A year-end decision must survive the next refresh unchanged."""

import numpy as np
import pandas as pd
import pytest

from tcd import validation as v
from tcd.config import BacktestConfig, RegimeParams, TiltParams


CFG = BacktestConfig(oos_start_year=2000, min_train_months=12)


def sample(n):
    dates = pd.date_range("1999-01-31", periods=n, freq="ME")
    sig = {key: np.zeros(n + 1) for key in v.SIGNAL_COLUMNS}
    sig["rv63"] = np.full(n + 1, 0.30)
    return v.BTData(dates, np.linspace(-0.02, 0.03, n), np.zeros(n), sig)


@pytest.mark.parametrize("params, expected", [
    ([RegimeParams(w_normal=0.60), RegimeParams(w_normal=0.25)], 0.25),
    ([TiltParams(base=0.60), TiltParams(base=0.63)], 0.60),
    ([TiltParams(base=0.60), TiltParams(base=0.80)], 0.80),
])
def test_january_refit_and_annual_costs(monkeypatch, params, expected):
    def replay(n):
        bt = sample(n)
        grid = v.run_grid(bt, params, CFG.cost_bps)
        # Force the second configuration to win only at the January refit.
        scores = iter([1, 0, 0, 1])
        monkeypatch.setattr(v, "objective", lambda *args: next(scores))
        return v.nested_walk_forward(bt, grid, CFG, 2001)

    live, history = replay(24), replay(27)
    assert live.folds[-1]["test_return"] is None
    assert live.target[-1] == history.executed[12] == expected
    np.testing.assert_allclose(history.target[:-1], history.executed[1:])
    assert history.folds[0]["test_return"] == pytest.approx(history.sim.nav[11] - 1)
    assert history.folds[1]["test_return"] == pytest.approx(
        history.sim.nav[-1] / history.sim.nav[11] - 1
    )


def test_fixed_rv63_uses_prior_signal_and_oos_costs():
    bt = sample(15)
    bt.sig["rv63"][13:] = 0.15
    rows = v.fixed_rv63(bt, CFG)
    assert [r["model"] for r in rows] == ["rv63_15", "rv63_20", "rv63_25"]
    assert rows[0]["months"] == 3
    assert rows[0]["avg_weight"] == pytest.approx((0.5 + 1 + 1) / 3)
    assert rows[0]["total_cost"] == pytest.approx(0.5 * CFG.cost_bps / 10000)
