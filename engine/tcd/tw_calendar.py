"""Remove carried-forward Yahoo bars on Taiwan market holidays.

Yahoo's daily series for Taiwan stocks contain bars on days the exchange
did not trade (national holidays, Lunar New Year, typhoon closures): mostly
the previous close repeated, sometimes a spurious price. The TAIEX series
(^TWII) from the same source does not have these bars, and its calendar
matched the official TWSE calendar wherever the official list was complete
(2025: 243/243 days; it never showed a bar on an official closure).

Rule (data layer, applied before the stock model; the model code and its
fingerprint are unchanged): inside the TAIEX coverage window, a Taiwan stock
bar is dropped if
  * ^TWII has no bar that day, or
  * ^TWII's close is exactly unchanged from its previous bar (a market-wide
    closure carried forward in the index too: e.g. typhoon days).
Bars before the first ^TWII bar are kept (no evidence). Bars after the last
^TWII bar are kept if their close moved (guards against an index series that
lags a day, while dropping the carried-forward bar Yahoo emits on a weekday
closure). An unchanged close there is kept too when the other Taiwan stocks
show the market traded that day (same MIN_NAMES / MOVED_SHARE rule as below):
on 2026-12-28 ^TWII's close was null, 2330 closed at 2,120 as on 12-24, and
its real bar was dropped while 17 of 18 names moved.

Index missing on a trading day (2026-11-25 fix): Yahoo sometimes returns a
^TWII row with a null close (the loader drops it, so the day has no index bar)
although the exchange traded. Most index gaps are real closures, so a day
inside the window without a usable ^TWII close counts as open only when the
stocks themselves show it: at least MIN_NAMES Taiwan stocks have a bar that
day and at least MOVED_SHARE of them closed at a different price than their
previous bar. Over the 138 such days since 1997 the highest share otherwise
was 56% (2012-01-02 holiday, 9 of 16) or a single name; 2026-11-25 had 18/18.
"""

from __future__ import annotations

import logging

import pandas as pd

log = logging.getLogger(__name__)

RULE = ("Taiwan stock bars dropped inside the ^TWII window when ^TWII has no bar that day or its close is "
        "unchanged from the previous bar (market closed; Yahoo carried a price forward); a day without a ^TWII "
        "close counts as open only if >= 5 Taiwan stocks have a bar and >= 80% of them moved; after the last ^TWII "
        "close an unchanged bar is dropped unless that day passes the same test")


MIN_NAMES, MOVED_SHARE = 5, 0.8


def market_open_days(twii_close: pd.Series) -> pd.DatetimeIndex:
    c = twii_close.dropna()
    return c.index[~(c.diff() == 0)]


def index_gap_days(twii_close: pd.Series, prices: dict[str, pd.DataFrame], tw_symbols: list[str]) -> dict:
    """Days inside the ^TWII window with a Taiwan stock bar but no usable ^TWII close,
    each with the stocks' evidence: {date: {moved, of, open}}."""
    c_idx = twii_close.dropna()
    if c_idx.empty:
        return {}
    lo, hi, have = c_idx.index[0], c_idx.index[-1], set(c_idx.index)
    closes = {s: prices[s]["close"].dropna() for s in tw_symbols}
    days = sorted({d for c in closes.values() for d in c.index if lo <= d <= hi and d not in have})
    return {d: _evidence(closes, d) for d in days}


def _evidence(closes: dict[str, pd.Series], d: pd.Timestamp) -> dict:
    """How many Taiwan stocks have a bar on `d` and how many of them moved: {moved, of, open}."""
    moved = of = 0
    for c in closes.values():
        if d not in c.index:
            continue
        prev = c[c.index < d]
        if prev.empty:
            continue
        of += 1
        moved += bool(c.loc[d] != prev.iloc[-1])
    return {"moved": moved, "of": of, "open": of >= MIN_NAMES and moved >= MOVED_SHARE * of}


def after_index_days(twii_close: pd.Series, prices: dict[str, pd.DataFrame], tw_symbols: list[str]) -> dict:
    """Days after the last usable ^TWII close with Taiwan stock bars, with the same evidence as
    index_gap_days: {date: {moved, of, open}}. On an open day a stock's unchanged close is a real
    price, not a carried-forward holiday bar (2026-12-28: ^TWII null, 2330 closed 2,120 as on 12-24)."""
    c_idx = twii_close.dropna()
    if c_idx.empty:
        return {}
    hi = c_idx.index[-1]
    closes = {s: prices[s]["close"].dropna() for s in tw_symbols}
    days = sorted({d for c in closes.values() for d in c.index if d > hi})
    return {d: _evidence(closes, d) for d in days}


def clean(prices: dict[str, pd.DataFrame], watchlist: dict, benchmark: str = "^TWII",
          max_listed: int = 5) -> tuple[dict[str, pd.DataFrame], dict]:
    """Return (prices with Taiwan holiday bars removed, report). Other symbols are untouched."""
    b = prices.get(benchmark)
    if b is None or b["close"].dropna().empty:
        log.warning("tw calendar: %s missing, Taiwan bars not cleaned", benchmark)
        return prices, {"rule": RULE, "applied": False, "reason": f"{benchmark} missing"}
    open_days = market_open_days(b["close"])
    lo, hi = b["close"].dropna().index[0], b["close"].dropna().index[-1]
    tw = [x["symbol"] for x in watchlist["stocks"] if x["market"] == "TW" and x["symbol"] in prices]
    gaps = index_gap_days(b["close"], prices, tw)
    recovered = sorted(d for d, v in gaps.items() if v["open"])
    if recovered:
        open_days = open_days.union(pd.DatetimeIndex(recovered))
        log.warning("tw calendar: %s has no close on %s but the stocks traded; kept as open day(s)",
                    benchmark, ", ".join(str(d.date()) for d in recovered))
    after_ev = after_index_days(b["close"], prices, tw)
    after_open = pd.DatetimeIndex(sorted(d for d, v in after_ev.items() if v["open"]))
    out, dropped = dict(prices), {}
    for spec in watchlist["stocks"]:
        s = spec["symbol"]
        if spec["market"] != "TW" or s not in prices:
            continue
        df = prices[s]
        idx = df.index
        inside = (idx >= lo) & (idx <= hi)
        bad = inside & ~idx.isin(open_days)
        # After the last ^TWII bar: an unchanged close is the typical carried-
        # forward holiday bar (e.g. a typhoon day while ^TWII still ends the day
        # before), unless the other Taiwan stocks show the market traded that
        # day (same >= 5 names / >= 80% moved rule as for gaps inside the window).
        after = idx > hi
        if after.any():
            c = df["close"]
            bad |= after & (c == c.shift(1)).to_numpy() & ~idx.isin(after_open)
        if bad.any():
            out[s] = df[~bad]
            dropped[s] = {"n": int(bad.sum()), "last": [str(d.date()) for d in idx[bad][-max_listed:]]}
    total = sum(v["n"] for v in dropped.values())
    log.info("tw calendar: dropped %d holiday bars across %d Taiwan stocks", total, len(dropped))
    return out, {"rule": RULE, "applied": True, "window": [str(lo.date()), str(hi.date())],
                 "total": total, "by_symbol": dropped,
                 "index_gap_open_days": {str(d.date()): gaps[d] for d in recovered},
                 "after_index_open_days": {str(d.date()): after_ev[d] for d in after_open}}
