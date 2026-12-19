"""Report-only monthly execution of the frozen holdout allocations."""
import hashlib
import json

import numpy as np
import pandas as pd

from .config import TiltParams
from .holdout import _summary, _window
from .validation import run

EXTRA_BPS = 10


def _factors(raw, cache, dates, risk, safe, evidence=None):
    """Split each monthly gross return at its first session's adjusted open."""
    name = "yahoo_XLK.json"
    payload = (cache / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != raw.manifest[name]["sha256"]:
        raise ValueError("XLK cache differs from refresh input")
    result = json.loads(payload)["chart"]["result"][0]
    if result["meta"]["symbol"] != "XLK" or not result["indicators"]["adjclose"][0]["adjclose"]:
        raise ValueError("Expected adjusted XLK bars")
    idx = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert(
        "America/New_York").tz_localize(None).normalize()
    opens = pd.Series(result["indicators"]["quote"][0]["open"], index=idx, dtype=float)
    start = dates[0] - pd.offsets.MonthEnd(2) + pd.Timedelta(days=1)
    bars = raw.xlk.loc[start:dates[-1], ["close", "adjclose"]]
    sessions = raw.ndx.loc[start:dates[-1]].index
    if (not bars.index.equals(sessions) or not sessions.is_unique
            or not sessions.is_monotonic_increasing or not idx.is_unique
            or not np.isfinite(bars).all().all() or (bars <= 0).any().any()):
        raise ValueError("Invalid XLK sessions")
    groups = bars.groupby(bars.index.to_period("M"))
    first, last = groups.head(1), groups.tail(1)
    if not last.index.to_period("M").equals(pd.period_range(start, dates[-1], freq="M")):
        raise ValueError("Missing XLK month")
    first = first.iloc[1:]
    close = last.adjclose.to_numpy()
    if not np.allclose(close[1:] / close[:-1], 1 + risk, atol=1e-9, rtol=0):
        raise ValueError("XLK disagrees with monthly returns")
    equity = (opens.reindex(first.index) * first.adjclose / first.close).to_numpy() / close[:-1]
    elapsed = (first.index - last.index[:-1]).days.to_numpy() - 6.5 / 24
    days = (last.index[1:] - last.index[:-1]).days.to_numpy()
    cash = (1 + safe) ** (elapsed / days)
    if not np.isfinite([equity, cash]).all() or np.min([equity, cash]) <= 0:
        raise ValueError("Missing or invalid first-session price or cash factor")
    if evidence is not None:
        for i, day in enumerate(first.index):
            evidence.append(dict(month=dates[i].strftime("%Y-%m"), session=day,
                                 raw_open=opens.at[day], adjusted_open=equity[i] * close[i],
                                 prior_adjusted_close=close[i], adjusted_close=close[i+1],
                                 risk_return=risk[i], cash_return=safe[i],
                                 pre_fill_cash_factor=cash[i]))
    return equity, cash


def _net(w, risk, safe, equity, cash, rate):
    """Index zero seeds December drift only. Subsequent months include turnover."""
    if not np.isfinite(w).all() or np.min(w) < 0 or np.max(w) > 1:
        raise ValueError("Invalid allocation")
    stock = w * (1 + risk) / equity
    after = stock + (1 - w) * (1 + safe) / cash
    held = stock[:-1] / after[:-1]
    before = held * equity[1:] + (1 - held) * cash[1:]
    actual = held * equity[1:] / before
    target = w[1:]
    # Signed trade x satisfies actual + x = target * (1 - rate * abs(x)).
    turnover = abs(target - actual) / (1 + np.sign(target - actual) * rate * target)
    return before * (1 - rate * turnover) * after[1:] - 1


def comparison(bt, wf, cfg, raw, cache):
    oos, window, dates = _window(bt, wf, cfg)
    weights = {"tilt_v3": wf.executed}
    for pct in (15, 20, 25):
        params = TiltParams(vol_input="rv63", vol_target=pct / 100, band=0.0)
        weights[f"rv63_{pct}"] = run(bt, params, cfg.cost_bps)[2].executed[oos]
    net = {key: np.empty(0) for key in weights}
    if len(dates):
        start = np.flatnonzero(window)[0] - 1
        if start < 0 or wf.dates[start] != dates[0] - pd.offsets.MonthEnd():
            raise ValueError("Missing December allocation")
        risk, safe = bt.risk[oos][start:], bt.safe[oos][start:]
        equity, cash = _factors(raw, cache, wf.dates[start:], risk, safe)
        rate = (cfg.cost_bps + EXTRA_BPS) / 10000
        net = {key: _net(w[start:], risk, safe, equity, cash, rate) for key, w in weights.items()}
    return dict(_summary(dates, net, bt.safe[oos][window]),
                base_bps=cfg.cost_bps, slippage_bps=EXTRA_BPS)
