"""Independent accounting for the two monthly holdouts. No production simulator."""
import hashlib
import json
import math
import statistics as stats

import pandas as pd

from tcd.config import EngineConfig, V3_DESIGN_DATE
from tcd.features import build_panel
from tcd.fetch import fetch_all
from tcd.promotion import spec_fingerprint

MODELS = ("tilt_v3", "rv63_15", "rv63_20", "rv63_25")
TRACKERS = ("holdout", "next_open")
TOL = 1e-9


def require(condition):
    if not condition:
        raise ValueError("Inconsistent snapshot or incomplete inputs")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def positions(panel, folds, first_year=2000):
    """Replay published annual decisions, carrying the last accepted target across years."""
    prior = None
    history = {}
    for expected_year, fold in enumerate(folds, first_year):
        year, p = fold["test_year"], fold["params"]
        require(year == expected_year and (fold is folds[-1] or fold["test_months"] == 12))
        require(fold["train_end"] == f"{year-1}-12-31")
        for month in range(1, fold["test_months"]+1):
            day = pd.Timestamp(year, month, 1)
            signal = panel.loc[day - pd.Timedelta(days=1)]
            base = p["base"]
            for field, key in (("val_z_proxy", "c_px"), ("val_z_pe", "c_pe"), ("capex_z", "c_capex")):
                if pd.notna(signal[field]):
                    base += signal[field] * p[key]
            new = max(0., min(1., base))
            if signal.earn_score < p["earn_threshold"]:
                new *= p["earn_cut"]
            vol = signal["vol_vix" if p["vol_input"] == "vix" else p["vol_input"]]
            if p["vol_target"] is not None and vol > p["vol_target"]:
                new *= p["vol_target"] / vol
            if prior is None or abs(prior-new) >= p["band"]:
                prior = new
            history[day.strftime("%Y-%m")] = prior
    return history


def market(raw, cache, months, weights):
    result = json.loads((cache / "yahoo_XLK.json").read_bytes())["chart"]["result"][0]
    require(result["meta"]["symbol"] == "XLK")
    idx = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(
        "America/New_York").tz_localize(None).normalize()
    require(idx.is_unique and idx.is_monotonic_increasing)
    opens = pd.Series(result["indicators"]["quote"][0]["open"], index=idx)
    bars = raw.xlk
    bills = raw.fred["tbill_3m"].dropna()
    rows = []
    for month in months:
        start = pd.Timestamp(month + "-01")
        end = start + pd.offsets.MonthEnd()
        sessions = raw.ndx.loc[start:end].index
        require(len(sessions) and sessions.equals(bars.loc[start:end].index))
        first, last = sessions[0], sessions[-1]
        window = bars.loc[bars.index < start, "adjclose"].tail(64)
        require(len(window) == 64 and window.index[-1] == raw.ndx.loc[:start-pd.Timedelta(days=1)].index[-1])
        rv = stats.stdev(math.log(b/a) for a, b in zip(window, window.iloc[1:])) * math.sqrt(252)
        prev = window.iloc[-1]
        opening = opens.at[first] * bars.at[first, "adjclose"] / bars.at[first, "close"]
        close = bars.at[last, "adjclose"]
        cash = bills.loc[bills.index < start].iloc[-1] / 1200
        require(all(math.isfinite(x) and x > 0 for x in (rv, prev, opening, close, 1+cash)))
        fraction = ((first-window.index[-1]).days - 6.5/24) / (last-window.index[-1]).days
        targets = dict(zip(MODELS, [weights[month]] + [min(1., x/rv) for x in (.15, .20, .25)]))
        rows.append(dict(month=month, session=str(first.date()), prior_rv63=rv, targets=targets,
                         raw_open=opens.at[first], adjusted_open=opening, prior_adjusted_close=prev,
                         adjusted_close=close, cash_return=cash, risk_return=close/prev-1,
                         pre_fill_cash_factor=(1+cash)**fraction, pre_fill_equity_factor=opening/prev))
    return rows


def account(rows, model, delayed):
    """Solve the after-fee allocation by bisection in dollars. December only seeds drift."""
    nav = 1.
    for i, m in enumerate(rows):
        w = m["targets"][model]
        stock, cash = 1+m["risk_return"], 1+m["cash_return"]
        gap, bill = m["pre_fill_equity_factor"], m["pre_fill_cash_factor"]
        if i == 0:
            held = (w*stock/gap) / (w*stock/gap + (1-w)*cash/bill)
            previous = w
            continue
        if delayed:
            carry = held
            shares = carry*nav*gap
            money = (1-carry)*nav*bill
            before = shares + money
            actual = shares / before
            low, high = -shares, money
            for _ in range(64):
                trade = (low+high)/2
                if shares+trade < w*(before-.0025*abs(trade)):
                    low = trade
                else:
                    high = trade
            value = (shares+trade)*stock/gap
            end = value + (money-trade-abs(trade)*.0025)*cash/bill
            held = value/end
        else:
            carry = actual = previous
            before = nav
            trade = (w-previous)*nav
            end = nav*(w*stock+(1-w)*cash)-.0015*abs(trade)
        yield dict(prior_target=previous, target=w, carry=carry, before_weight=actual,
                   nav_start=nav, nav_before_fill=before, signed_trade=trade, nav_end=end,
                   base_cost=abs(trade)*.0015, slippage=abs(trade)*.001 if delayed else 0.,
                   net_return=end/nav-1)
        nav, previous = end, w


def performance(returns, bills):
    peak = nav = 1.
    dd = 0.
    for r in returns:
        nav *= 1+r
        peak = max(nav, peak)
        dd = min(dd, nav/peak-1)
    result = dict(period_return=nav-1, final_nav=nav, max_dd=dd, cagr=None, ann_vol=None, sharpe=None)
    if len(returns) >= 12:
        excess = [r-s for r, s in zip(returns, bills, strict=True)]
        sd = stats.stdev(excess)
        result.update(cagr=nav**(12/len(returns))-1, ann_vol=stats.stdev(returns)*math.sqrt(12),
                      sharpe=stats.mean(excess)/sd*math.sqrt(12) if sd else None)
    return result


def difference(expected, actual):
    if expected is None:
        require(actual is None)
        return 0.
    require(type(actual) in (int, float) and math.isfinite(actual) and math.isfinite(expected))
    return abs(float(expected)-actual)


def compare(rows, v, private):
    public = v["execution_ledger"]
    require(public["entries"] == private["entries"] and len(rows) >= 2)
    require(rows[0]["month"] == "2026-12" and rows[1]["month"] == "2027-01")
    errors = []
    for source in (public, private):
        require(source["first_month"] == "2027-01" and source["as_of"] == v["as_of"])
        for raw, saved in zip(rows, source["market"], strict=True):
            require(raw["month"] == saved["month"] and raw["session"] == saved["session"])
            for key in ("risk_return", "cash_return", "prior_rv63", "pre_fill_cash_factor"):
                errors.append(difference(raw[key], saved[key]))
            keys = ("pre_fill_equity_factor",) if source is public else (
                "raw_open", "adjusted_open", "prior_adjusted_close", "adjusted_close")
            errors.extend(difference(raw[k], saved[k]) for k in keys)
            errors.extend(difference(raw["targets"][k], saved["targets"][k]) for k in MODELS)
    entries = {(e["tracker"], e["model"], e["month"]): e for e in public["entries"]}
    require(len(entries) == len(public["entries"]) == (len(rows)-1)*8)
    output = []
    for tracker in TRACKERS:
        h = v[tracker]
        require(h["first_month"] == "2027-01" and h["dates"] == [m["month"] for m in rows[1:]])
        if tracker == "next_open":
            require(h["base_bps"] == 15 and h["slippage_bps"] == 10)
        for model, reported in zip(MODELS, h["models"], strict=True):
            require(reported["model"] == model)
            results = list(account(rows, model, tracker == "next_open"))
            returns = [e["net_return"] for e in results]
            delta = [max(errors)]
            for month, e, value in zip(h["dates"], results, reported["monthly_returns"], strict=True):
                ledger = entries[tracker, model, month]
                delta.extend(difference(x, ledger[k]) for k, x in e.items())
                delta.append(difference(e["net_return"], value))
            metrics = performance(returns, [m["cash_return"] for m in rows[1:]])
            if model == "tilt_v3":
                reference = metrics["period_return"]
            metrics["v3_minus_model_pp"] = None if model == "tilt_v3" else 100*(reference-metrics["period_return"])
            delta.extend(difference(x, reported[k]) for k, x in metrics.items())
            output.append(dict(tracker=tracker, model=model, max_error=max(delta),
                               passed=max(delta) <= TOL, nav=metrics["final_nav"], monthly_return=returns[-1]))
    return output


def replay(cache, health, v, month):
    cfg = EngineConfig()
    require(V3_DESIGN_DATE == v["candidate"]["design_date"] == "2026-12-19")
    require(spec_fingerprint(cfg.tilt_grid, cfg.features, cfg.backtest) ==
            cfg.promotion.spec_fingerprint == v["config"]["promotion"]["spec_fingerprint"])
    require(v["config"]["backtest"]["cost_bps"] == 15)
    require(health["ok"] and not health["allow_stale"] and health["as_of"] == v["as_of"])
    for name, meta in health["raw_manifest"].items():
        require("/" not in name and ".." not in name)
        require(digest(cache/name) == meta["sha256"])
    require(json.loads((cache/"manifest.json").read_bytes()) == health["raw_manifest"])
    require(digest(cache/"execution_ledger.json") == v["execution_ledger"]["private_sha256"])
    private = json.loads((cache/"execution_ledger.json").read_bytes())
    require(private["xlk_sha256"] == v["execution_ledger"]["xlk_sha256"] ==
            health["raw_manifest"]["yahoo_XLK.json"]["sha256"])
    raw = fetch_all(cache, cfg, offline=True)
    require(set(raw.manifest) == set(health["raw_manifest"]))
    panel = build_panel(raw, cfg.features)
    require(panel.loc[~panel.partial].index[-1].strftime("%Y-%m") == month)
    months = pd.period_range("2026-12", month, freq="M").astype(str).tolist()
    weights = positions(panel, v["candidate"]["folds"])
    return compare(market(raw, cache, months, weights), v, private)
