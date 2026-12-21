"""Twelve Data daily closes (keyed API), a second source for US stocks (official check and close fill).

GET https://api.twelvedata.com/time_series
    ?symbol=AAPL&interval=1day&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD

`end_date` is exclusive for daily bars, so one extra day is requested. The
key comes from TWELVE_DATA_API_KEY and is sent as a private query parameter:
it never enters the cache name, the manifest URL, logs or error messages.
Without a key the source is not used. Requests are spaced to stay inside the
per-minute credit limit (Basic plan: 8 credits per minute, 1 per request).
"""

from __future__ import annotations

import json
import math
import os
import time

import pandas as pd

from .http import FetchError
from .store import RawStore

URL = "https://api.twelvedata.com/time_series"
KEY_ENV = "TWELVE_DATA_API_KEY"
MIN_INTERVAL_S = 8.0  # 60 s / 8 credits per minute, rounded up
_last_request = [0.0]


def api_key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def cache_name(symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> str:
    return f"twelvedata_{symbol}_{start:%Y%m%d}_{end:%Y%m%d}.json"


def available(store: RawStore, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> bool:
    """Live runs use the source only with a key. An offline replay uses it only
    where the original run cached a response, so a run without a key replays
    exactly as it ran (Twelve Data absent, not failed)."""
    if getattr(store, "offline", False):
        root = getattr(store, "root", None)
        return root is not None and (root / cache_name(symbol, start, end)).exists()
    return bool(api_key())


def _throttle() -> None:
    wait = _last_request[0] + MIN_INTERVAL_S - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_request[0] = time.monotonic()


def parse(raw: bytes, symbol: str) -> pd.Series:
    """Date -> close. Raises FetchError on an error payload or any invalid row."""
    try:
        payload = json.loads(raw)
        if payload.get("status") != "ok" or payload["meta"]["symbol"] != symbol:
            raise ValueError
        rows = payload["values"]
        if not isinstance(rows, list) or not rows:
            raise ValueError
        closes = {}
        for row in rows:
            day = pd.Timestamp(pd.to_datetime(row["datetime"], format="%Y-%m-%d"))
            price = float(row["close"])
            if day in closes or not math.isfinite(price) or price <= 0:
                raise ValueError
            closes[day] = price
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FetchError(f"Twelve Data {symbol}: invalid daily history") from None
    return pd.Series(closes, dtype=float).sort_index()


def fetch_range(store: RawStore, symbol: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    key = api_key()
    if not store.offline:
        if not key:
            raise FetchError("Twelve Data: no API key configured")
        _throttle()
    params = {"symbol": symbol, "interval": "1day", "start_date": f"{start:%Y-%m-%d}",
              "end_date": f"{end + pd.Timedelta(days=1):%Y-%m-%d}", "outputsize": 5000, "format": "JSON"}
    raw = store.get(cache_name(symbol, start, end), URL, params=params,
                    private_params=None if store.offline else {"apikey": key})
    return parse(raw, symbol).loc[start:end]
