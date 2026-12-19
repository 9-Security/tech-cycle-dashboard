"""Read-only, common-window comparison. Never used for selection or promotion."""

from __future__ import annotations

import numpy as np
import pandas as pd

from .backtest import max_drawdown, metrics
from .config import BacktestConfig, TiltParams
from .validation import BTData, WalkForward, run

FIRST_MONTH = "2027-01"


def comparison(bt: BTData, wf: WalkForward, cfg: BacktestConfig) -> dict:
    """Use completed months from prepare() and preserve December-to-January turnover."""
    oos, window, dates = _window(bt, wf, cfg)
    # Slice net returns, never restart a portfolio at the holdout boundary.
    returns = {"tilt_v3": wf.sim.ret[window]}
    for pct in (15, 20, 25):
        params = TiltParams(vol_input="rv63", vol_target=pct / 100, band=0.0)
        _, _, sim = run(bt, params, cfg.cost_bps)
        returns[f"rv63_{pct}"] = sim.ret[oos][window]
    return _summary(dates, returns, bt.safe[oos][window])


def _window(bt, wf, cfg):
    oos = bt.dates.year >= cfg.oos_start_year
    if not bt.dates[oos].equals(wf.dates):
        raise ValueError("v3 and RV63 evaluation dates differ")
    window = wf.dates >= pd.Timestamp(FIRST_MONTH)
    dates = wf.dates[window]
    expected = pd.date_range(FIRST_MONTH, wf.dates[-1], freq="ME")
    if not dates.equals(expected):
        raise ValueError("Incomplete monthly holdout window")

    return oos, window, dates


def _summary(dates, returns, safe):
    rows = []
    for model, net in returns.items():
        if not np.isfinite(net).all():
            raise ValueError(f"Non-finite holdout returns for {model}")
        nav = np.cumprod(1 + net)
        annual = metrics(net, safe) if len(net) >= 12 else {}
        total = float(nav[-1] - 1) if len(net) else None
        rows.append({
            "model": model,
            "monthly_returns": net.tolist(),
            "period_return": total,
            "final_nav": float(nav[-1]) if len(net) else None,
            "max_dd": max_drawdown(nav) if len(net) else None,
            "v3_minus_model_pp": 100 * (rows[0]["period_return"] - total) if rows and len(net) else None,
            "cagr": annual.get("cagr"),
            "ann_vol": annual.get("ann_vol"),
            "sharpe": annual.get("sharpe"),
        })
    return {"first_month": FIRST_MONTH, "dates": dates.strftime("%Y-%m").tolist(), "models": rows}
