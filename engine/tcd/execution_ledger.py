"""Snapshot of simulated fills. Never an input to selection or promotion."""
import math

import numpy as np
import pandas as pd

from . import holdout, next_open


def build(bt, wf, cfg, raw, cache, validation):
    oos, _, dates = holdout._window(bt, wf, cfg)
    seed = pd.Timestamp(holdout.FIRST_MONTH) - pd.offsets.MonthEnd()
    book = dict(schema=1, first_month=holdout.FIRST_MONTH, market=[], entries=[])
    if wf.dates[-1] < seed:
        return book
    start = wf.dates.get_loc(seed)
    risk, safe = bt.risk[oos][start:], bt.safe[oos][start:]
    equity, cash = next_open._factors(raw, cache, wf.dates[start:], risk, safe, book["market"])
    book["xlk_sha256"] = raw.manifest["yahoo_XLK.json"]["sha256"]
    # Signals have one leading month. The final signal is for the next period.
    rv = bt.sig["rv63"][:-1][oos][start:]
    if not np.isfinite(rv).all() or np.min(rv) <= 0:
        raise ValueError("Invalid RV63 input")
    weights = {"tilt_v3": wf.executed[start:]}
    for pct in (15, 20, 25):
        weights[f"rv63_{pct}"] = np.minimum(1., pct / 100 / rv)
    for i, market in enumerate(book["market"]):
        market["prior_rv63"] = rv[i]
        market["targets"] = {model: w[i] for model, w in weights.items()}
    for tracker in ("holdout", "next_open"):
        report = validation[tracker]
        if not report or report["dates"] != dates.strftime("%Y-%m").tolist():
            raise ValueError(f"Missing or inconsistent {tracker}")
        for row, (model, w) in zip(report["models"], weights.items(), strict=True):
            if row["model"] != model or len(row["monthly_returns"]) != len(dates):
                raise ValueError(f"Misaligned {tracker} {model}")
            nav = 1.
            # Seed with December's post-fill stock and cash, then mark to close.
            stock = w[0] * (1 + risk[0]) / equity[0]
            liquid = (1 - w[0]) * (1 + safe[0]) / cash[0]
            held = stock / (stock + liquid)
            for i, published in enumerate(row["monthly_returns"], 1):
                target = w[i]
                if tracker == "next_open":
                    carry = held
                    stock = nav * carry * equity[i]
                    liquid = nav * (1 - carry) * cash[i]
                    before = stock + liquid
                    actual = stock / before
                    delta = target * before - stock
                    extra = next_open.EXTRA_BPS
                    rate = (cfg.cost_bps + extra) / 10000
                    trade = delta / (1 + math.copysign(rate, delta) * target)
                    stock = (stock + trade) * (1 + risk[i]) / equity[i]
                    liquid = (liquid - trade - abs(trade) * rate) * (1 + safe[i]) / cash[i]
                    end = stock + liquid
                    held = stock / end
                else:
                    carry = actual = w[i-1]
                    before = nav
                    extra = 0
                    trade = nav * (target - actual)
                    end = nav * (1 + target * risk[i] + (1-target) * safe[i])
                    end -= abs(trade) * cfg.cost_bps / 10000
                net = end / nav - 1
                if not math.isclose(net, published, rel_tol=0, abs_tol=1e-12):
                    raise ValueError(f"Return mismatch for {tracker} {model} {dates[i-1]}")
                book["entries"].append(dict(
                    month=report["dates"][i-1], tracker=tracker, model=model,
                    prior_target=w[i-1], carry=carry, before_weight=actual, target=target,
                    nav_start=nav, nav_before_fill=before, signed_trade=trade,
                    base_cost=abs(trade)*cfg.cost_bps/10000, slippage=abs(trade)*extra/10000,
                    net_return=net, nav_end=end))
                nav = end
            if len(dates) and not math.isclose(nav, row["final_nav"], rel_tol=1e-12):
                raise ValueError(f"NAV mismatch for {tracker} {model}")
    return book


def public_view(book, digest):
    """Allowlist derived fields for Pages. Keep individual prices in private storage."""
    fields = ("month", "session", "risk_return", "cash_return", "pre_fill_cash_factor",
              "prior_rv63", "targets")
    market = [dict({k: m[k] for k in fields},
                   pre_fill_equity_factor=m["adjusted_open"] / m["prior_adjusted_close"])
              for m in book["market"]]
    return dict(book, market=market, private_sha256=digest)
