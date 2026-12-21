import json
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from audit import monthly, replay
from tcd import execution_ledger, holdout, next_open
from tcd.backtest import simulate
from tcd.config import BacktestConfig, TiltParams
from tcd.export import clean
from tcd.validation import SIGNAL_COLUMNS, WalkForward, prepare


def fixture(tmp_path, n):
    months = pd.period_range("2026-12", periods=n+1, freq="M").astype(str).tolist()
    days = pd.bdate_range("2026-07-01", pd.Period(months[-1]).end_time)
    x = np.arange(len(days))
    adj = 100*np.exp(np.cumsum(.002+.025*np.sin(x*.51)))
    bars = pd.DataFrame(dict(close=2*adj, adjclose=adj), index=days)
    bills = pd.Series(3+np.cos(x*.05), index=days)
    result = dict(meta=dict(symbol="XLK"), timestamp=[int(d.timestamp())+15*3600 for d in days],
                  indicators=dict(quote=[dict(open=list(2*adj*(1+.01*np.sin(x))))],
                                  adjclose=[dict(adjclose=list(adj))]))
    path = tmp_path/"yahoo_XLK.json"
    path.write_text(json.dumps(dict(chart=dict(result=[result]))))
    raw = SimpleNamespace(ndx=bars, xlk=bars, fred={"tbill_3m": bills},
                          manifest={path.name: dict(sha256=replay.digest(path))})
    dates = pd.date_range("2026-11-30", periods=n+2, freq="ME")
    panel = pd.DataFrame(0., index=dates, columns=list(dict.fromkeys(SIGNAL_COLUMNS)))
    panel["partial"] = False
    panel["risk_ret"] = bars.adjclose.resample("ME").last().pct_change()
    panel["safe_ret"] = bills.resample("ME").last().shift()/1200
    panel["rv63"] = np.log(bars.adjclose).diff().rolling(63).std().resample("ME").last()*np.sqrt(252)
    cfg = BacktestConfig(train_start="2026-12-31", oos_start_year=2026)
    bt = prepare(panel, cfg)
    weights = np.resize([.6, .25, .25, 1., 0.], n+1)
    wf = WalkForward(bt.dates, weights, weights, np.zeros(bt.n), simulate(bt.risk, bt.safe, weights, 15))
    v = dict(holdout=holdout.comparison(bt, wf, cfg), as_of="test",
             next_open=next_open.comparison(bt, wf, cfg, raw, tmp_path))
    private = execution_ledger.build(bt, wf, cfg, raw, tmp_path, v)
    private["as_of"] = v["as_of"]
    v["execution_ledger"] = execution_ledger.public_view(private, "test")
    rows = replay.market(raw, tmp_path, months, dict(zip(months, weights)))
    return rows, clean(v), clean(private)


@pytest.mark.parametrize("n", [1, 12, 14])
def test_eight_replays(tmp_path, n):
    rows, v, private = fixture(tmp_path, n)
    results = replay.compare(rows, v, private)
    assert len(results) == 8 and all(r["passed"] for r in results)
    assert "open_price" not in json.dumps(results, allow_nan=False)
    assert all(set(r) == {"tracker", "model", "passed", "monthly_return", "nav", "max_error"} for r in results)


@pytest.mark.parametrize("field", ["open", "fee", "nav", "spread", "return"])
def test_discrepancies(tmp_path, field):
    rows, v, private = fixture(tmp_path, 2)
    model = v["next_open"]["models"][2]
    if field == "open":
        private["market"][1]["raw_open"] += 1
    elif field == "fee":
        for ledger in [private, v["execution_ledger"]]:
            ledger["entries"][0]["base_cost"] += .001
    elif field == "nav":
        model["final_nav"] += .01
    elif field == "spread":
        model["v3_minus_model_pp"] -= .1
    else:
        model["monthly_returns"][0] -= .1
    assert not all(r["passed"] for r in replay.compare(rows, v, private))


def test_reject_missing_and_nonfinite(tmp_path):
    rows, v, private = fixture(tmp_path, 1)
    v["holdout"]["models"][0]["final_nav"] = float("nan")
    with pytest.raises(ValueError):
        replay.compare(rows, v, private)
    private["entries"].pop()
    with pytest.raises(ValueError):
        replay.compare(rows, v, private)


def test_annual_band_and_lag():
    p = TiltParams(base=.5, c_px=.2, band=.1).to_dict()
    dates = pd.date_range("2025-12-31", periods=15, freq="ME")
    panel = pd.DataFrame(0., index=dates, columns=list(dict.fromkeys(SIGNAL_COLUMNS)))
    panel.loc["2026-12-31", "val_z_proxy"] = .2
    panel.loc["2027-01-31", "val_z_proxy"] = 1.
    folds = [dict(test_year=y, train_end=f"{y-1}-12-31", test_months=n, params=p)
             for y, n in [(2026, 12), (2027, 2)]]
    w = replay.positions(panel, folds, first_year=2026)
    assert w["2026-12"] == w["2027-01"] == .5
    assert w["2027-02"] == pytest.approx(.7)


def test_month_selection():
    assert list(monthly.due(date(2027, 1, 31), {})) == []
    assert list(monthly.due(date(2027, 2, 1), {})) == [("2027-02", "2027-01")]
    history = {"2027-01": dict(status="pass"), "2027-02": dict(status="unverified")}
    assert list(monthly.due(date(2027, 3, 2), history)) == [("2027-03", "2027-02")]


def test_unavailable_is_not_pass(tmp_path, monkeypatch):
    path = tmp_path/"output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    monkeypatch.setenv("RESTORED", "failure")
    (tmp_path/"receipt.json").write_text('{"month":"2027-01"}')
    monthly.audit(tmp_path)
    assert "status=unverified" in path.read_text()


def test_snapshot_selection_and_public_output(tmp_path, monkeypatch):
    engine = tmp_path/"engine"
    engine.mkdir()
    (tmp_path/"data").mkdir()
    (tmp_path/"data/execution_audit.json").write_text('{"months": {}}')
    monkeypatch.chdir(engine)
    monkeypatch.setenv("GITHUB_RUN_ID", "456")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path/"out"))
    monkeypatch.setattr(monthly, "due", lambda *args: [("2027-02", "2027-01")])
    monkeypatch.setattr(monthly, "first", lambda *args: dict(commit="a"*40, run="123",
                        sha256={"validation.json": "b"*64}))
    def read(cmd):
        if cmd[1] == "tag":
            return b"tag"
        if "validation.json" in cmd[-1]:
            return b'{"refresh_run_id": "123", "as_of": "snapshot"}'
        return b'{"as_of":"snapshot","panel_end":"2027-01-31","raw_archive":{"index":"runs/123-2-full.json"}}'
    monkeypatch.setattr(monthly.subprocess, "check_output", read)
    monthly.select(tmp_path, False)
    assert "index=runs/123-2-full.json" in (tmp_path/"out").read_text()
    monkeypatch.setenv("RESTORED", "success")
    def fail(*args):
        raise ValueError("private input must never be logged")
    monkeypatch.setattr(replay, "replay", fail)
    monthly.audit(tmp_path)
    public = (tmp_path/"out").read_text()
    assert "unverified" in public and "private input" not in public
