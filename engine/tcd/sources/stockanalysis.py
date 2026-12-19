"""Stock Analysis daily history. Use the close (c), never adjusted close (a)."""

from __future__ import annotations

import json
import math
from datetime import datetime

import pandas as pd

from .http import FetchError
from .store import RawStore

URL = "https://api.stockanalysis.com/api/symbol/s/{symbol}/history"


def parse(raw: bytes, symbol: str) -> pd.Series:
    try:
        payload = json.loads(raw)
        if payload["status"] != 200 or not isinstance(payload["data"], list) or not payload["data"]:
            raise ValueError
        closes = {}
        for row in payload["data"]:
            day = datetime.strptime(row["t"], "%Y-%m-%d")
            price = row["c"]
            if (day in closes or type(price) not in (float, int)
                    or not math.isfinite(price) or price <= 0):
                raise ValueError
            closes[day] = float(price)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise FetchError(f"Stock Analysis {symbol}: invalid daily history") from None
    return pd.Series(closes).sort_index()


def fetch_range(store: RawStore, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    raw = store.get(f"stockanalysis_{symbol}_{start:%Y%m%d}_{end:%Y%m%d}.json",
                    URL.format(symbol=symbol), params={"range": "6M"})
    return parse(raw, symbol).loc[start:end]
