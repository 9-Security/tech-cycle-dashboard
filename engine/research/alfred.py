"""Standalone ALFRED sensitivity study. Run from engine with python -m research.alfred."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd

from tcd.backtest import metrics
from tcd.config import EngineConfig
from tcd.export import clean
from tcd.features import macro_quarterly_asof, rolling_z
from tcd.sources.store import RawStore
from tcd.validation import nested_walk_forward, prepare, run_grid, sharpe_diff_test

URL = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
# First archived vintages, as listed on ALFRED's series download pages.
FIRST = {"CP": "1972-07-21", "GDP": "1991-12-04", "A679RC1Q027SBEA": "2013-02-28"}
IT = "A679RC1Q027SBEA"


def parse_batch(raw, sid, dates):
    """Require the exact requested vintage headers, never a latest-only CSV."""
    frame = pd.read_csv(io.BytesIO(raw), na_values=["."], index_col=0)
    expected = [f"{sid}_{d:%Y%m%d}" for d in dates]
    if list(frame.columns) != expected or frame.index.name != "observation_date":
        raise ValueError(f"{sid}: unexpected vintage headers")
    frame.index = pd.to_datetime(frame.index, format="%Y-%m-%d")
    if (not frame.index.is_unique or not frame.index.is_monotonic_increasing
            or not frame.index.is_quarter_start.all()):
        raise ValueError(f"{sid}: invalid quarterly dates")
    result = {}
    for name, date in zip(expected, dates):
        values = frame[name].dropna().astype(float)
        if (values.empty or not np.isfinite(values).all() or values.index[-1] + pd.offsets.QuarterEnd(0) > date
                or (np.diff(values.index.to_period("Q").asi8) != 1).any()):
            raise ValueError(f"{sid}: incomplete or invalid vintage {date.date()}")
        result[date] = values
    return result


def fetch(store, sid, dates):
    dates = sorted(set(dates))
    result = {}
    for i in range(0, len(dates), 10):
        block = dates[i:i + 10]
        params = {"id": ",".join([sid] * len(block)),
                  "vintage_date": ",".join(d.strftime("%Y-%m-%d") for d in block)}
        tag = hashlib.sha256(params["vintage_date"].encode()).hexdigest()[:16]
        name = f"{sid}_{tag}.csv"
        if not store.offline:
            time.sleep(0.5)
        raw = store.get(name, URL, params=params)
        if store.offline and store.cached_meta(name).get("sha256") != store.manifest[name]["sha256"]:
            raise ValueError(f"{name}: missing or mismatched archive hash")
        result.update(parse_batch(raw, sid, block))
    return result


def windows(panel, cfg):
    # Include the prior decision for the first training return and all refits.
    first = pd.Timestamp(cfg.backtest.train_start) - pd.offsets.MonthEnd()
    decisions = panel.loc[~panel.partial & (panel.index >= first)]
    earn = decisions.index[decisions.earn_src == "FRED"]
    cap = decisions.index[decisions.capex_src == "FRED"]
    if len(earn) and earn[0] < pd.Timestamp(FIRST["CP"]):
        raise ValueError("CP requested before first vintage")
    return earn, cap, cap[cap >= pd.Timestamp(max(FIRST[IT], FIRST["GDP"]))]


def download(panel, cfg, snapshot, store):
    earn, _, paired = windows(panel, cfg)
    books = {sid: fetch(store, sid, [*dates, snapshot])
             for sid, dates in (("CP", earn), ("GDP", paired), (IT, paired))}
    store.save_manifest()
    return books


def score(levels, months, kind, f, use_latest_release=False):
    """Rebuild a trailing window using only the snapshot at this decision."""
    x = macro_quarterly_asof(levels, months, f.macro_lag_days)
    if use_latest_release:
        x.iloc[-1] = levels.iloc[-1]
    if kind == "earn":
        growth = x / x.shift(f.earn_growth_months) - 1
        value = growth / growth.rolling(f.earn_std_window, min_periods=f.earn_std_min_proxy).std()
    else:
        value = rolling_z(x, f.capex_z_window, f.capex_z_min_proxy)
    if not np.isfinite(value.iloc[-1]):
        raise ValueError(f"{kind}: insufficient history at {months[-1]}")
    return float(value.iloc[-1])


def levels(books, day, kind):
    if kind == "earn":
        return books["CP"][day]
    # Do not combine a historical denominator with a modern investment series.
    return (books[IT][day] / books["GDP"][day]).dropna()


def scenarios(panel, books, snapshot, cfg):
    earn, cap, paired = windows(panel, cfg)
    f = cfg.features
    variants = {key: panel.copy() for key in ("matched", "earn_only", "vintage", "released")}
    for kind, dates in (("earn", earn), ("capex", paired)):
        latest = levels(books, snapshot, kind)
        # Reject a snapshot or transformation that cannot reproduce the
        # published six-decimal proxy, including the pre-ALFRED capex era.
        check_dates = earn if kind == "earn" else cap
        column = "earn_score" if kind == "earn" else "capex_z"
        for day in check_dates:
            reference = score(latest, panel.index[panel.index <= day], kind, f)
            if not np.isclose(reference, panel.at[day, column], atol=5.01e-7, rtol=0):
                raise ValueError(f"{kind}: snapshot differs from published panel at {day}")
        for day in dates:
            history = panel.index[panel.index <= day]
            known = levels(books, day, kind)
            if known.empty or known.index[-1] > day or (day - known.index[-1]).days > 365:
                raise ValueError(f"{kind}: missing or stale vintage at {day}")
            # Match the exact available quarters, changing only their values.
            # Older BEA series can start in 1946 while the reference starts
            # in 1947. Only the panel and its pre-panel lag buffer are needed.
            known = known.loc[history[0] - pd.DateOffset(years=1):]
            required = f.earn_std_window + f.earn_growth_months if kind == "earn" else f.capex_z_window
            first_needed = history[-required:][0]
            if (known.empty or known.index[0] + pd.offsets.QuarterEnd(0)
                    + pd.Timedelta(days=f.macro_lag_days) > first_needed):
                raise ValueError(f"{kind}: truncated vintage at {day}")
            revised = latest.loc[known.index]
            control = score(revised, history, kind, f)
            vintage = score(known, history, kind, f)
            # Only relax the lag on the already released quarters. Keep the
            # historical rolling window calendar fixed for the other months.
            vals = {"matched": control, "earn_only": vintage if kind == "earn" else control,
                    "vintage": vintage, "released": score(known, history, kind, f, use_latest_release=True)}
            for name, frame in variants.items():
                value = round(vals[name], 6)
                if kind == "earn":
                    frame.at[day, "earn_score"] = value
                else:
                    frame.at[day, "capex_z"] = value
                    frame.at[day, "overheat_score"] = round((frame.at[day, "val_z"] + value) / 2, 6)
    return {"published": panel, **variants}


def replay(panel, cfg, grid):
    bt = prepare(panel, cfg.backtest)
    runs = run_grid(bt, list(grid), cfg.backtest.cost_bps)
    wf = nested_walk_forward(bt, runs, cfg.backtest, bt.dates[-1].year)
    safe = bt.safe[bt.dates.year >= cfg.backtest.oos_start_year]
    return wf, safe


def compare(frames, cfg, last_proxy):
    results = {}
    for model, grid in (("v2", cfg.grid), ("v3", cfg.tilt_grid)):
        runs = {name: replay(frame, cfg, grid) for name, frame in frames.items()}
        control = runs["matched"][0]
        rows = {}
        for name, (wf, safe) in runs.items():
            if not wf.dates.equals(control.dates) or not np.isfinite(wf.sim.ret).all():
                raise ValueError("Invalid or misaligned comparison")
            row = {"changed_refits": [a["test_year"] for a, b in zip(wf.folds, control.folds)
                                      if a["params"] != b["params"]]}
            for period, mask in (("full", wf.dates <= wf.dates[-1]),
                                 ("proxy", wf.dates <= last_proxy + pd.offsets.MonthEnd())):
                m = metrics(wf.sim.ret[mask], safe[mask])
                row[period] = {k: m[k] for k in ("months", "cagr", "sharpe", "max_dd", "final_nav")}
                row[period]["changed_weights"] = int(np.sum(abs(wf.executed[mask] - control.executed[mask]) > 1e-9))
            rows[name] = row
        for label, left, right in (("revision_effect", "vintage", "matched"),
                                   ("timing_effect", "released", "vintage")):
            a, b = runs[left][0], runs[right][0]
            rows[label] = {
                "contrast": f"{left} minus {right}",
                "cagr_pp": 100 * (rows[left]["full"]["cagr"] - rows[right]["full"]["cagr"]),
                "max_dd_pp": 100 * (rows[left]["full"]["max_dd"] - rows[right]["full"]["max_dd"]),
                "sharpe": sharpe_diff_test(a.sim.ret, b.sim.ret, runs[left][1]),
            }
        results[model] = rows
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    cfg = EngineConfig()
    data = Path(__file__).resolve().parents[2] / "data"
    path = data / "panel_monthly.csv"
    health = json.loads((data / "health.json").read_text())
    snapshot = pd.Timestamp(health["as_of"][:8])
    panel = pd.read_csv(path, index_col=0, parse_dates=True)
    panel = panel.loc[~panel.partial].copy()
    if (not health["ok"] or health.get("allow_stale") or panel.index[-1] > snapshot
            or str(panel.index[-1].date()) != health["panel_end"]
            or not panel.index.equals(pd.date_range(panel.index[0], panel.index[-1], freq="ME"))):
        raise ValueError("Unhealthy or inconsistent source panel")
    store = RawStore(Path(".cache/alfred") / str(snapshot.date()), offline=args.offline)
    books = download(panel, cfg, snapshot, store)
    frames = scenarios(panel, books, snapshot, cfg)
    earn, cap, paired = windows(panel, cfg)
    report = {"oos_start": cfg.backtest.oos_start_year, "oos_end": health["panel_end"],
              "snapshot": str(snapshot.date()), "panel_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
              "vintage_sha256": {k: v["sha256"] for k, v in store.manifest.items()},
              "earn_months": len(earn), "capex_months": len(cap), "paired_capex_months": len(paired),
              "proxy_last_return": str((max(earn.max(), cap.max()) + pd.offsets.MonthEnd()).date()),
              "results": compare(frames, cfg, max(earn.max(), cap.max()))}
    print(json.dumps(clean(report), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
