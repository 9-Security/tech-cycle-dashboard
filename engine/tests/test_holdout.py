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


def opening_data(tmp_path, bt, gap=1.1):
    import hashlib
    from types import SimpleNamespace

    previous = pd.Timestamp("2026-11-30")
    prices = [100.]
    dates = [previous]
    opens = [100.]
    for end, r in zip(bt.dates, bt.risk):
        first = end.replace(day=1) + pd.offsets.BDay(1)
        dates.extend([first, pd.offsets.BDay().rollback(end)])
        last = prices[-1]
        prices.extend([last, last * (1 + r)])
        opens.extend([last * gap, last * gap])
    # Use a different raw price scale to exercise open adjustment.
    bars = pd.DataFrame({"adjclose": prices, "close": np.array(prices) * 2}, index=dates)
    result = {"meta": {"symbol": "XLK"},
              "timestamp": [int(d.timestamp()) + 15 * 3600 for d in dates],
              "indicators": {"quote": [{"open": [x * 2 for x in opens]}],
                             "adjclose": [{"adjclose": prices}]}}
    payload = json.dumps({"chart": {"result": [result]}}).encode()
    name = "yahoo_XLK.json"
    (tmp_path / name).write_bytes(payload)
    return SimpleNamespace(xlk=bars, ndx=bars.copy(),
                           manifest={name: {"sha256": hashlib.sha256(payload).hexdigest()}})


def test_next_open_waits_for_complete_january():
    from tcd import next_open

    report = next_open.comparison(*sample(0), CFG, None, None)
    assert report["dates"] == [] and report["first_month"] == "2027-01"
    assert len(report["models"]) == 4
    assert all(m["final_nav"] is None for m in report["models"])


def test_next_open_inherits_december_and_sells_at_january_open(tmp_path):
    from tcd import next_open

    bt, wf = sample(1)
    bt.safe = np.zeros(bt.n)
    report = next_open.comparison(bt, wf, CFG, opening_data(tmp_path, bt), tmp_path)
    assert report["base_bps"] + report["slippage_bps"] == 25
    assert report["dates"] == ["2027-01"]
    assert [m["model"] for m in report["models"]] == ["tilt_v3", "rv63_15", "rv63_20", "rv63_25"]
    for m, target in zip(report["models"], [.4, .5, 2/3, 5/6]):
        sold = (1 - target) / (1 - .0025 * target)
        nav = 1.1 * (1 - .0025 * sold) * (target * .9 / 1.1 + 1 - target)
        assert m["monthly_returns"] == pytest.approx([nav - 1])
        assert m["final_nav"] == pytest.approx(nav)
        assert m["sharpe"] is None


def test_unchanged_target_pays_for_drift():
    from tcd.next_open import _net

    # A doubling in December turns 50% into 2/3 before January's rebalance.
    ones = np.ones(2)
    r = _net(ones / 2, np.array([1., 0.]), ones - 1, ones, ones, .0025)
    assert r[0] == pytest.approx(-.0025 * (2/3 - .5) / (1 - .0025 * .5))


def test_next_open_annual_metrics_and_no_future_leakage(tmp_path):
    from tcd import next_open

    reports = []
    for n in (11, 12):
        bt, wf = sample(n)
        reports.append(next_open.comparison(bt, wf, CFG, opening_data(tmp_path, bt), tmp_path))
    for short, full in zip(*(r["models"] for r in reports)):
        assert short["monthly_returns"] == full["monthly_returns"][:11]
        assert short["cagr"] is None
        assert full["cagr"] == pytest.approx(full["final_nav"] - 1)
        assert np.isfinite(full["sharpe"])


@pytest.mark.parametrize("problem", ["missing_open", "hash", "session", "return"])
def test_next_open_issue_does_not_affect_standard_holdout(tmp_path, problem):
    from tcd.cli import _next_open

    bt, wf = sample(1)
    raw = opening_data(tmp_path, bt, gap=0 if problem == "missing_open" else 1.1)
    if problem == "hash":
        (tmp_path / "yahoo_XLK.json").write_bytes(b"{}")
    elif problem == "session":
        raw.xlk = raw.xlk.drop(raw.xlk.index[-2])
    elif problem == "return":
        raw.xlk.iloc[-1, 0] *= 1.1
    issues = []
    assert _next_open(bt, wf, CFG, raw, tmp_path, issues) is None
    assert issues[0]["component"] == "next_open"
    assert comparison(bt, wf, CFG)["dates"] == ["2027-01"]


@pytest.mark.parametrize("n", [0, 1, 12])
def test_execution_ledger_reconciles_and_keeps_prices_private(tmp_path, n):
    from tcd import execution_ledger, next_open

    bt, wf = sample(n)
    raw = opening_data(tmp_path, bt)
    report = dict(holdout=comparison(bt, wf, CFG),
                  next_open=next_open.comparison(bt, wf, CFG, raw, tmp_path))
    book = execution_ledger.build(bt, wf, CFG, raw, tmp_path, report)
    assert len(book["entries"]) == 8*n
    assert book["market"][0]["month"] == "2026-12"
    assert book["market"][0]["raw_open"] == pytest.approx(220)
    public = execution_ledger.public_view(book, "abc")
    assert public["market"][0]["pre_fill_equity_factor"] == pytest.approx(1.1)
    assert "raw_open" not in json.dumps(clean(public), allow_nan=False)
    assert "adjusted_open" not in public["market"][0]
    if not n:
        return
    for e in public["entries"]:
        assert e["base_cost"] == pytest.approx(abs(e["signed_trade"]) * .0015)
        slip = .001 if e["tracker"] == "next_open" else 0
        assert e["slippage"] == pytest.approx(abs(e["signed_trade"]) * slip)
        if e["month"] == "2027-01":
            assert e["carry"] == pytest.approx(1)
            assert e["nav_start"] == 1
            assert e["signed_trade"] < 0
        if e["month"] == "2027-02" and e["model"] == "tilt_v3":
            if slip:
                assert e["carry"] != pytest.approx(e["target"])
            else:
                assert e["signed_trade"] == 0
    report["next_open"]["models"][0]["monthly_returns"][0] += .01
    with pytest.raises(ValueError, match="Return mismatch"):
        execution_ledger.build(bt, wf, CFG, raw, tmp_path, report)
