"""FRED observations with public CSV, optional API and public table sources."""

from __future__ import annotations

import io
import json
import logging
import os
import re

import numpy as np
import pandas as pd

from .http import FetchError
from .store import RawStore

log = logging.getLogger(__name__)
CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
API_URL = "https://api.stlouisfed.org/fred/series/observations"
TABLE_URL = "https://fred.stlouisfed.org/data/"


def fetch_series(store: RawStore, series_id: str) -> pd.Series:
    key = os.environ.get("FRED_API_KEY", "").strip()
    sources = {
        "csv": (CSV_URL, {"id": series_id}, parse_csv),
        "json": (API_URL, {"series_id": series_id, "file_type": "json"}, parse_api),
        "html": (TABLE_URL + series_id, {}, parse_table),
    }
    prefix = f"fred_{series_id}."
    if store.offline:
        # PIT and archive restores must replay the selected format even if a
        # previous run left another file in the cache. Legacy caches are CSV.
        formats = [ext for ext in sources if store.cached_meta(prefix + ext)] or ["csv"]
        if len(formats) != 1:
            raise FetchError(f"fred {series_id}: ambiguous cached sources")
    else:
        formats = ["csv", "json", "html"] if key else ["csv", "html"]

    for ext in formats:
        url, params, parse = sources[ext]
        name = prefix + ext
        try:
            private = {"api_key": key} if ext == "json" and not store.offline else None
            raw = store.get(name, url, params=params, private_params=private)
            if store.offline:
                digest = store.cached_meta(name).get("sha256")
                if digest and store.manifest[name]["sha256"] != digest:
                    raise FetchError(f"fred {series_id}: cached input hash mismatch")
            series = parse(raw, series_id)
        except FetchError as exc:
            store.manifest.pop(name, None)
            if store.offline:
                raise
            log.warning("FRED %s %s failed: %s", series_id, ext, exc)
            continue
        log.info("FRED %s via %s through %s", series_id, ext, series.index[-1].date())
        return series
    raise FetchError(f"fred {series_id}: all configured sources failed")


def _series(dates, values, sid):
    try:
        index = pd.DatetimeIndex(pd.to_datetime(dates, format="%Y-%m-%d"), name="date")
        numeric = pd.to_numeric(pd.Series(values).replace({".": None, "": None}), errors="raise")
        result = pd.Series(numeric.to_numpy(dtype=float), index=index).dropna()
    except (TypeError, ValueError, OverflowError):
        raise FetchError(f"fred {sid}: invalid observation") from None
    if (result.empty or index.hasnans or not index.is_unique or not index.is_monotonic_increasing
            or not np.isfinite(result).all()):
        raise FetchError(f"fred {sid}: empty or invalid series")
    return result


def parse_csv(raw: bytes, series_id: str) -> pd.Series:
    try:
        df = pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)
    except (ValueError, UnicodeError):
        raise FetchError(f"fred {series_id}: cannot parse CSV") from None
    if len(df.columns) != 2 or df.columns[1] != series_id:
        raise FetchError(f"fred {series_id}: unexpected CSV columns")
    return _series(df.iloc[:, 0], df[series_id], series_id)


def parse_api(raw: bytes, series_id: str) -> pd.Series:
    try:
        payload = json.loads(raw)
        rows = payload["observations"]
        if payload["offset"] != 0 or len(rows) != payload["count"]:
            raise FetchError(f"fred {series_id}: incomplete API response")
        return _series([r["date"] for r in rows], [r["value"] for r in rows], series_id)
    except (ValueError, KeyError, TypeError):
        raise FetchError(f"fred {series_id}: invalid API response") from None


def parse_table(raw: bytes, series_id: str) -> pd.Series:
    """Read FRED's table and its embedded continuation without running scripts."""
    html = raw.decode("utf-8", errors="replace")
    identity = re.search(r'>Series ID</th>\s*<td>([^<]+)</td>', html)
    span = re.search(r'>Date Range</th>\s*<td>([0-9-]+) to ([0-9-]+)</td>', html)
    table = re.search(r'<table id="data-table-observations"[^>]*>(.*?)</table>', html, re.S)
    if not identity or identity[1] != series_id or not span or not table:
        raise FetchError(f"fred {series_id}: missing or mismatched table")
    rows = re.findall(r'<th[^>]*>([0-9-]+)</th>\s*<td[^>]*>\s*([^<]+)</td>', table[1])
    if len(rows) != table[1].count('scope="row"'):
        raise FetchError(f"fred {series_id}: malformed table row")
    extra = re.search(r'<div id="extra-rows">(.*?)</div>', html, re.S)
    if extra:
        for line in extra[1].split("#")[1:]:
            date, sep, value = line.strip().partition("|")
            if not sep or not value.strip():
                raise FetchError(f"fred {series_id}: malformed continuation")
            rows.append((date, value.strip()))
    if not rows or (rows[0][0], rows[-1][0]) != span.groups():
        raise FetchError(f"fred {series_id}: incomplete table")
    dates, values = zip(*rows)
    return _series(dates, values, series_id)
