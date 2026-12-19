"""Independent XLK execution sensitivity study. Run from engine/ with -m research.execution."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from tcd import model_tilt
from tcd.backtest import metrics, simulate
from tcd.config import EngineConfig, TiltParams, V3_DESIGN_DATE
from tcd.promotion import spec_fingerprint
from tcd.sources.store import RawStore
from tcd.sources.yahoo import fetch_daily
from tcd.validation import nested_walk_forward, prepare, run_grid

DATA = Path(__file__).resolve().parents[2] / "data"


def load_prices(store):
    bars = fetch_daily(store, "XLK")
    calendar = fetch_daily(store, "^NDX").index
    for name, meta in store.manifest.items():
        if store.offline and store.cached_meta(name).get("sha256") != meta["sha256"]:
            raise ValueError(f"Unverified cached input: {name}")
    result = json.loads((store.root / "yahoo_XLK.json").read_bytes())["chart"]["result"][0]
    if result["meta"]["symbol"] != "XLK" or not result["indicators"].get("adjclose"):
        raise ValueError("Expected adjusted XLK prices")
    dates = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(
        "America/New_York").tz_localize(None).normalize()
    if not dates.is_unique or not dates.is_monotonic_increasing:
        raise ValueError("Invalid XLK dates")
    bars["open"] = pd.Series(result["indicators"]["quote"][0]["open"], index=dates)
    store.save_manifest()
    return bars, calendar


def fill_factors(bars, calendar, dates, risk, safe):
    """Gross XLK and T-bill factors before each month's rebalance."""
    start = dates[0] - pd.offsets.MonthEnd(2) + pd.Timedelta(days=1)
    bars = bars.loc[start:dates[-1], ["open", "close", "adjclose"]]
    sessions = calendar[(calendar >= start) & (calendar <= dates[-1])]
    if (not bars.index.equals(sessions) or not sessions.is_unique
            or not sessions.is_monotonic_increasing or not np.isfinite(bars).all().all()
            or (bars <= 0).any().any()):
        raise ValueError("Missing or invalid XLK sessions")
    groups = bars.groupby(bars.index.to_period("M"))
    first, last = groups.head(1), groups.tail(1)
    if not first.index.to_period("M").equals(pd.period_range(start, dates[-1], freq="M")):
        raise ValueError("Missing month")
    closes = last.adjclose.to_numpy()
    if not np.allclose(closes[1:] / closes[:-1], 1 + risk, atol=5e-6, rtol=0):
        raise ValueError("XLK returns disagree with panel")
    pre_close = first.adjclose.to_numpy()[1:] / closes[:-1]
    pre_open = pre_close * (first.open / first.close).to_numpy()[1:]
    days = (last.index[1:] - last.index[:-1]).days.to_numpy()
    elapsed = (first.index[1:] - last.index[:-1]).days.to_numpy()
    ones = np.ones(len(dates))
    return {"month_end": (ones, ones),
            "next_open": (pre_open, (1 + safe) ** ((elapsed - 6.5 / 24) / days)),
            "next_close": (pre_close, (1 + safe) ** (elapsed / days))}


def execute(weights, risk, safe, pre, policy, bps):
    """Return monthly net returns and dollars traded per dollar of pre-fill NAV."""
    if policy not in ("reset", "monthly", "on_change") or not 0 <= bps < 10000:
        raise ValueError("Invalid policy or costs")
    if (not len(weights) or not np.isfinite([weights, risk, safe, *pre]).all()
            or np.min(weights) < 0 or np.max(weights) > 1 or np.min(pre) <= 0
            or min(np.min(risk), np.min(safe)) <= -1):
        raise ValueError("Invalid weights or return factors")
    rate = bps / 10000
    held = weights[0]
    returns, trades = [], []
    for i, (target, r, s, a, b) in enumerate(zip(weights, risk, safe, *pre, strict=True)):
        before = held * a + (1 - held) * b
        actual = held * a / before
        rebalance = i > 0 and (policy != "on_change" or target != weights[i - 1])
        w = target if rebalance else actual
        # Solve actual + signed_trade = w * (1 - rate * abs(signed_trade)).
        trade = abs(w - actual) / (1 + np.sign(w - actual) * rate * w)
        equity = w * (1 + r) / a
        after = equity + (1 - w) * (1 + s) / b
        returns.append(before * (1 - rate * trade) * after - 1)
        trades.append(trade)
        held = target if policy == "reset" else equity / after
    return np.array(returns), np.array(trades)


def summarize(ret, safe, trades):
    m = metrics(ret, safe)
    return {k: round(float(m[k]), 8) for k in ("cagr", "sharpe", "max_dd", "final_nav")} | {
        "ann_turnover": round(float(trades.mean() * 12), 8)}


def study(store):
    cfg = EngineConfig()
    bc = cfg.backtest
    fingerprint = spec_fingerprint(cfg.tilt_grid, cfg.features, bc)
    path = DATA / "panel_monthly.csv"
    health = json.loads((DATA / "health.json").read_text())
    validation = json.loads((DATA / "validation.json").read_text())
    panel = pd.read_csv(path, index_col=0, parse_dates=True)
    panel = panel.loc[~panel.partial]
    if (not health["ok"] or health["allow_stale"] or validation["as_of"] != health["as_of"]
            or fingerprint != cfg.promotion.spec_fingerprint
            or not panel.index.equals(pd.date_range(panel.index[0], health["panel_end"], freq="ME"))):
        raise ValueError("Inconsistent source data or strategy fingerprint")
    bt = prepare(panel, bc)
    mask = bt.dates.year >= bc.oos_start_year
    dates, risk, safe = bt.dates[mask], bt.risk[mask], bt.safe[mask]
    if not panel.loc[dates, "risk_src"].eq("XLK").all() or not np.isfinite(safe).all():
        raise ValueError("Expected XLK and T-bills")
    grid = run_grid(bt, list(cfg.tilt_grid), bc.cost_bps)
    wf = nested_walk_forward(bt, grid, bc, dates[-1].year)
    weights = {"tilt_v3": wf.executed}
    for pct in (15, 20, 25):
        params = TiltParams(vol_target=pct / 100, band=0.)
        weights[f"rv63_{pct}"] = model_tilt.components(bt.sig, params)["raw"][:-1][mask]
    fills = fill_factors(*load_prices(store), dates, risk, safe)
    published = {m["model"]: m for m in validation["model_comparison"]}
    results = {}
    for model, w in weights.items():
        base = simulate(risk, safe, w, bc.cost_bps)
        control = summarize(base.ret, safe, np.abs(np.diff(w, prepend=w[0])))
        if any(not np.isclose(value, published[model][k], atol=1e-4, rtol=0)
               for k, value in control.items()):
            raise ValueError(f"Published baseline mismatch: {model} {control}")
        rows = []
        for timing, pre in fills.items():
            for policy in ("reset", "monthly", "on_change"):
                for extra in (0, 5, 10, 25):
                    ret, trades = execute(w, risk, safe, pre, policy, bc.cost_bps + extra)
                    rows.append(dict(timing=timing, policy=policy, extra_bps=extra,
                                     **summarize(ret, safe, trades)))
        results[model] = dict(control=control, scenarios=rows)
    return dict(start=str(dates[0].date()), end=str(dates[-1].date()), months=len(dates),
                design_date=V3_DESIGN_DATE, fingerprint=fingerprint, base_bps=bc.cost_bps,
                panel_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                sources=store.manifest, results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    print(json.dumps(study(RawStore(".cache/execution", offline=args.offline)), allow_nan=False))
