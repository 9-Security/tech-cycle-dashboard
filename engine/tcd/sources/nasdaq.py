"""Daily closes from Nasdaq's public quote API (second source for US stocks).

GET https://api.nasdaq.com/api/quote/{SYMBOL}/historical
    ?assetclass=stocks&fromdate=YYYY-MM-DD&todate=YYYY-MM-DD&limit=N

Covers NYSE- and Nasdaq-listed names (consolidated closes). Dates come as
MM/DD/YYYY and closes as "$101.19". The API rejects requests without a
browser-style User-Agent; a generic one is used (no contact details).
"""

from __future__ import annotations

import json
import re
from datetime import datetime

import pandas as pd

from .http import FetchError
from .store import RawStore

URL = "https://api.nasdaq.com/api/quote/{symbol}/historical"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; tech-cycle-dashboard research)", "Accept": "application/json"}


def _num(s) -> float | None:
    t = str(s).strip().removeprefix("$")
    if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:[.][0-9]+)?", t):
        return None
    t = t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return None


def parse(raw: bytes, symbol: str) -> pd.Series:
    """Date -> close. Raises FetchError on an error payload."""
    try:
        p = json.loads(raw)
    except ValueError as exc:
        raise FetchError(f"nasdaq {symbol}: not JSON ({exc})") from exc
    try:
        data = p["data"]
        rows = data["tradesTable"]["rows"]
        if data.get("symbol", symbol) != symbol or not isinstance(rows, list) or not rows:
            raise ValueError
        out = {}
        for r in rows:
            d = pd.Timestamp(datetime.strptime(r["date"], "%m/%d/%Y"))
            price = _num(r["close"])
            if pd.isna(d) or d in out or price is None or not 0 < price < float("inf"):
                raise ValueError
            out[d] = price
    except (KeyError, TypeError, ValueError):
        raise FetchError(f"nasdaq {symbol}: invalid historical quotes") from None
    return pd.Series(out, dtype=object).sort_index()


def fetch_range(store: RawStore, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    raw = store.get(f"nasdaq_{symbol}_{start:%Y%m%d}_{end:%Y%m%d}.json", URL.format(symbol=symbol), headers=HEADERS,
                    params={"assetclass": "stocks", "fromdate": f"{start:%Y-%m-%d}", "todate": f"{end:%Y-%m-%d}",
                            "limit": 200})
    return parse(raw, symbol)
