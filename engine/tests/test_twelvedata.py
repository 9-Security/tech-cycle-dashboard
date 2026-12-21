import json
import logging
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from tcd import close_fill
from tcd.official_check import OfficialConfig, run
from tcd.sources import twelvedata
from tcd.sources.http import FetchError
from tcd.sources.store import RawStore

KEY = "td-test-key-0123456789"


def bars(symbol="AAPL", rows=(("2026-12-01", "101"), ("2026-11-30", "100"))):
    return json.dumps({"meta": {"symbol": symbol, "interval": "1day"}, "status": "ok",
                       "values": [{"datetime": d, "close": c} for d, c in rows]}).encode()


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(twelvedata, "MIN_INTERVAL_S", 0.0)
    close_fill.reset()


def test_parse_sorts_daily_closes():
    s = twelvedata.parse(bars(), "AAPL")
    assert list(s.index) == list(pd.to_datetime(["2026-11-30", "2026-12-01"]))
    assert list(s) == [100.0, 101.0]


@pytest.mark.parametrize("raw", [
    json.dumps({"code": 401, "message": "invalid key", "status": "error"}).encode(),
    bars(symbol="MSFT"),
    bars(rows=()),
    bars(rows=(("2026-12-01", "0"),)),
    bars(rows=(("2026-12-01", "nan"),)),
    bars(rows=(("2026-12-01", "1"), ("2026-12-01", "2"))),
    bars(rows=(("2026-12-01 09:30:00", "1"),)),
    b"not json",
])
def test_invalid_payloads_are_fetch_errors(raw):
    with pytest.raises(FetchError, match="invalid daily history"):
        twelvedata.parse(raw, "AAPL")


def test_request_is_end_exclusive_and_key_stays_private(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    seen = []

    def get(url, **kwargs):
        seen.append(kwargs["params"])
        return SimpleNamespace(status_code=200, content=bars())

    monkeypatch.setattr(requests, "get", get)
    store = RawStore(tmp_path)
    d = pd.Timestamp("2026-12-01")
    s = twelvedata.fetch_range(store, "AAPL", pd.Timestamp("2026-11-30"), d)
    assert list(s) == [100.0, 101.0]
    assert seen[0]["end_date"] == "2026-12-02" and seen[0]["apikey"] == KEY
    store.save_manifest()
    for path in tmp_path.iterdir():
        assert KEY not in path.read_text() and KEY not in path.name


def test_transport_error_never_quotes_the_key(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)

    def get(url, **kwargs):
        raise requests.ConnectionError(f"failed: {url}?apikey={kwargs['params']['apikey']}")

    monkeypatch.setattr(requests, "get", get)
    caplog.set_level(logging.DEBUG)
    d = pd.Timestamp("2026-12-01")
    with pytest.raises(FetchError) as err:
        twelvedata.fetch_range(RawStore(tmp_path, retries=1), "AAPL", d, d)
    assert KEY not in str(err.value) and KEY not in caplog.text


def test_response_echoing_the_key_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    monkeypatch.setattr(requests, "get", lambda url, **kw: SimpleNamespace(
        status_code=200, content=json.dumps({"status": "error", "message": KEY}).encode()))
    d = pd.Timestamp("2026-12-01")
    with pytest.raises(FetchError):
        twelvedata.fetch_range(RawStore(tmp_path), "AAPL", d, d)
    assert not any(KEY in p.read_text() for p in tmp_path.iterdir() if p.is_file())


def test_no_key_means_no_request(monkeypatch, tmp_path):
    monkeypatch.delenv(twelvedata.KEY_ENV, raising=False)
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("request sent"))
    d = pd.Timestamp("2026-12-01")
    assert not twelvedata.available(RawStore(tmp_path), "AAPL", d, d)
    with pytest.raises(FetchError, match="no API key"):
        twelvedata.fetch_range(RawStore(tmp_path), "AAPL", d, d)


def test_requests_are_spaced(monkeypatch):
    clock, slept = [100.0], []
    monkeypatch.setattr(twelvedata, "MIN_INTERVAL_S", 8.0)
    monkeypatch.setattr(twelvedata, "_last_request", [0.0])
    monkeypatch.setattr(twelvedata.time, "monotonic", lambda: clock[0])

    def sleep(s):
        slept.append(s)
        clock[0] += s

    monkeypatch.setattr(twelvedata.time, "sleep", sleep)
    twelvedata._throttle()
    clock[0] += 3.0
    twelvedata._throttle()
    assert slept == [5.0]


def _us_run(tmp_path, names, offline=False):
    wl = {"stocks": [{"symbol": s, "market": "US"} for s in names]}
    days = pd.to_datetime(["2026-11-30", "2026-12-01"])
    prices = {s: pd.DataFrame({"close": [100., 101.]}, index=days) for s in names}
    return run(prices, wl, RawStore(tmp_path, offline=offline, timeout=60, retries=1), "now",
               cfg=OfficialConfig(pause_s=0, backoff_s=0), markets=("US",))


def test_check_uses_twelve_data_after_nasdaq_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if "nasdaq.com" in url:
            raise requests.ReadTimeout("timeout")
        assert "api.twelvedata.com" in url, "Stock Analysis must not be asked"
        return SimpleNamespace(status_code=200, content=bars(kwargs["params"]["symbol"]))

    monkeypatch.setattr(requests, "get", get)
    names = ["AAPL", "MSFT", "AMZN"]
    report = _us_run(tmp_path, names)
    assert sum("nasdaq.com" in u for u in calls) == 2  # provider breaker
    for row in report["stocks"].values():
        assert row["venue"] == "Twelve Data" and row["status"] == "ok" and row["compared"] == 2
    monkeypatch.delenv(twelvedata.KEY_ENV)
    replay = _us_run(tmp_path, names, offline=True)
    assert {r["venue"] for r in replay["stocks"].values()} == {"Twelve Data"}
    assert len(calls) == 5


def test_check_without_key_skips_twelve_data_silently(monkeypatch, tmp_path):
    monkeypatch.delenv(twelvedata.KEY_ENV, raising=False)

    def get(url, **kwargs):
        assert "twelvedata" not in url
        raise requests.ReadTimeout("timeout")

    monkeypatch.setattr(requests, "get", get)
    report = _us_run(tmp_path, ["AAPL"])
    assert "Twelve Data" not in report["stocks"]["AAPL"]["source_errors"]


def test_twelve_data_partial_coverage_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)

    def get(url, **kwargs):
        if "twelvedata" in url:
            return SimpleNamespace(status_code=200, content=bars(rows=(("2026-12-01", "101"),)))
        raise requests.ReadTimeout("timeout")

    monkeypatch.setattr(requests, "get", get)
    row = _us_run(tmp_path, ["AAPL"])["stocks"]["AAPL"]
    assert row["status"] == "unavailable"
    assert "incomplete coverage" in row["source_errors"]["Twelve Data"]


# ---- close fill -------------------------------------------------------------

def test_close_fill_confirms_with_twelve_data_first(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200,
                               content=bars("XLK", rows=(("2026-11-23", "162.35"),)))

    monkeypatch.setattr(requests, "get", get)
    src, px, why = close_fill.us_close(RawStore(tmp_path), "XLK", "2026-11-23")
    assert (src, px, why) == ("Twelve Data", 162.35, None)
    assert len(calls) == 1 and "twelvedata" in calls[0]


def test_close_fill_falls_back_to_bounded_nasdaq(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    seen = []

    def get(url, **kwargs):
        seen.append((url, kwargs["timeout"]))
        if "twelvedata" in url:  # no bar for that day yet
            return SimpleNamespace(status_code=200, content=bars("XLK", rows=(("2026-11-20", "149"),)))
        raise requests.ReadTimeout("timeout")

    monkeypatch.setattr(requests, "get", get)
    src, px, why = close_fill.us_close(RawStore(tmp_path, timeout=60, retries=4), "XLK", "2026-11-23")
    assert px is None and "no Twelve Data close" in why and "Nasdaq" in why
    nasdaq = [t for u, t in seen if "nasdaq.com" in u]
    # one short attempt per asset class (stocks, etf), no retries
    assert nasdaq == [close_fill.NASDAQ_TIMEOUT_S] * 2


def test_twelve_data_disagreement_is_final(monkeypatch, tmp_path):
    monkeypatch.setenv(twelvedata.KEY_ENV, KEY)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200,
                               content=bars("XLK", rows=(("2026-11-23", "170.00"),)))

    monkeypatch.setattr(requests, "get", get)
    src, px, _ = close_fill.us_close(RawStore(tmp_path), "XLK", "2026-11-23")
    assert src == "Twelve Data" and px == 170.0
    assert not any("nasdaq.com" in u for u in calls)
