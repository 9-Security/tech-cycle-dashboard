import json

import numpy as np
import pandas as pd
import pytest

from tcd.backtest import simulate
from tcd.config import BacktestConfig
from tcd.export import clean
from tcd.holdout import comparison
from tcd.validation import SIGNAL_COLUMNS, WalkForward, prepare

CFG = BacktestConfig(train_start="2026-12-31", oos_start_year=2026)


def sample(n):
    # November signal, December holding, n complete months and a partial month.
    dates = pd.date_range("2026-11-30", periods=n + 3, freq="ME")
    panel = pd.DataFrame(0., index=dates, columns=list(dict.fromkeys(SIGNAL_COLUMNS)))
    panel["partial"] = dates == dates[-1]
    panel["safe_ret"] = 0.001
    panel["risk_ret"] = np.resize([0.05, 0.6, -0.10, 0.15], len(dates))
    panel["rv63"] = 0.30
    panel.iloc[0, panel.columns.get_loc("rv63")] = 0.15
    panel.iloc[2, panel.columns.get_loc("rv63")] = 0.60
    bt = prepare(panel, CFG)
    weights = np.r_[1., np.full(n, 0.4)]
    sim = simulate(bt.risk, bt.safe, weights, CFG.cost_bps)
    wf = WalkForward(bt.dates, weights, weights.copy(), np.zeros(bt.n), sim)
    return bt, wf


def test_partial_january_has_no_returns():
    report = comparison(*sample(0), CFG)
    assert report["first_month"] == "2027-01"
    assert report["dates"] == []
    assert [m["model"] for m in report["models"]] == ["tilt_v3", "rv63_15", "rv63_20", "rv63_25"]
    for row in report["models"]:
        assert row["monthly_returns"] == []
        assert row["final_nav"] is row["period_return"] is row["max_dd"] is None
    json.dumps(clean(report), allow_nan=False)


def test_january_uses_december_signal_and_inherits_turnover_for_every_model():
    report = comparison(*sample(1), CFG)
    assert report["dates"] == ["2027-01"]
    for row, weight in zip(report["models"], [0.4, 0.5, 2/3, 5/6]):
        net = -0.10 * weight + 0.001 * (1 - weight) - 0.0015 * (1 - weight)
        assert row["monthly_returns"] == pytest.approx([net])
        assert row["period_return"] == pytest.approx(net)
        assert row["final_nav"] == pytest.approx(1 + net)
        assert row["max_dd"] == pytest.approx(net)
        assert row["cagr"] is row["ann_vol"] is row["sharpe"] is None


def test_shared_window_compounding_and_spreads():
    bt, wf = sample(12)
    report = comparison(bt, wf, CFG)
    v3, rv15, *_ = report["models"]
    assert report["dates"][-1] == "2027-12"
    assert v3["monthly_returns"] == pytest.approx(wf.sim.ret[1:])
    assert rv15["monthly_returns"][1] == pytest.approx(0.25 * 0.15 + 0.75 * 0.001 - 0.25 * 0.0015)
    assert v3["v3_minus_model_pp"] is None
    for row in report["models"]:
        r = np.array(row["monthly_returns"])
        assert row["cagr"] == pytest.approx(np.prod(1 + r) - 1)
        assert row["ann_vol"] == pytest.approx(r.std(ddof=1) * np.sqrt(12))
        assert row["sharpe"] == pytest.approx((r.mean() - 0.001) / r.std(ddof=1) * np.sqrt(12))
        if row is not v3:
            assert row["v3_minus_model_pp"] == pytest.approx(100 * (v3["period_return"] - row["period_return"]))
    for short, long in zip(comparison(*sample(11), CFG)["models"], report["models"]):
        assert short["sharpe"] is None
        assert short["monthly_returns"] == long["monthly_returns"][:11]


def test_reject_misaligned_or_missing_months():
    bt, wf = sample(2)
    wf.dates = wf.dates + pd.offsets.MonthEnd()
    with pytest.raises(ValueError, match="dates differ"):
        comparison(bt, wf, CFG)
    bt.dates = wf.dates + pd.offsets.MonthEnd()
    wf.dates = bt.dates
    with pytest.raises(ValueError, match="Incomplete"):
        comparison(bt, wf, CFG)


def test_benchmarks_match_fixed_rv63_returns_with_december_costs():
    from tcd.validation import fixed_rv63

    bt, wf = sample(18)
    tracked = comparison(bt, wf, CFG)["models"][1:]
    # December was fully invested for all three, with no initial turnover.
    for row, full in zip(tracked, fixed_rv63(bt, CFG)):
        assert row["model"] == full["model"]
        assert row["final_nav"] * (1 + bt.risk[0]) == pytest.approx(full["final_nav"])


def test_holdout_failure_is_reported_not_fatal():
    from tcd.cli import _holdout

    bt, wf = sample(2)
    issues = []
    assert _holdout(bt, wf, CFG, issues)["dates"] == ["2027-01", "2027-02"]
    assert issues == []
    wf.dates = wf.dates + pd.offsets.MonthEnd()
    assert _holdout(bt, wf, CFG, issues) is None
    assert issues[0]["component"] == "holdout" and "dates differ" in issues[0]["error"]
