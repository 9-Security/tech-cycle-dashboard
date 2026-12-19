"""Exercise source selection through the real HTTP retry and raw-cache layers."""

import json
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from tcd.sources import fred, http
from tcd.sources.store import RawStore

CSV = b"observation_date,GDP\n2025-01-01,1.25\n2025-04-01,.\n2025-07-01,2.50\n"
TABLE = b"""
<th>Series ID</th><td>GDP</td>
<th>Date Range</th><td>2025-01-01 to 2025-07-01</td>
<table id="data-table-observations">
<tr><th scope="row">2025-01-01</th><td> 1.25</td></tr>
</table>
<div id="extra-rows">
#2025-04-01| .
#2025-07-01| 2.50
</div>
"""
API = {"count": 3, "offset": 0, "observations": [
    {"date": "2025-01-01", "value": "1.25"},
    {"date": "2025-04-01", "value": "."},
    {"date": "2025-07-01", "value": "2.50"},
]}


@pytest.fixture
def responses(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    queue, calls, waits = [], [], []

    def request(url, **kwargs):
        calls.append((url, kwargs["params"]))
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, content = reply
        return SimpleNamespace(status_code=status, content=content)

    monkeypatch.setattr(http.requests, "get", request)
    monkeypatch.setattr(http.time, "sleep", waits.append)
    return queue, calls, waits


def test_csv_retry_backoff(tmp_path, responses):
    queue, calls, waits = responses
    queue.extend([(429, b""), (503, b""), (200, CSV)])
    assert fred.fetch_series(RawStore(tmp_path), "GDP").tolist() == [1.25, 2.5]
    assert waits == [1, 2]
    assert all(url == fred.CSV_URL for url, _ in calls)


def test_table_recovery_and_pit_replay(tmp_path, responses):
    queue, calls, waits = responses
    queue.extend([(403, b""), (200, TABLE)])
    store = RawStore(tmp_path)
    live = fred.fetch_series(store, "GDP")
    pd.testing.assert_series_equal(live, fred.parse_csv(CSV, "GDP"))
    assert [url for url, _ in calls] == [fred.CSV_URL, fred.TABLE_URL + "GDP"]
    assert not waits
    store.save_manifest()
    (tmp_path / "fred_GDP.csv").write_bytes(b"stale")
    offline = RawStore(tmp_path, offline=True)
    pd.testing.assert_series_equal(fred.fetch_series(offline, "GDP"), live)
    assert offline.manifest == store.manifest
    (tmp_path / "fred_GDP.html").write_bytes(TABLE.replace(b"1.25", b"1.26"))
    with pytest.raises(http.FetchError, match="hash mismatch"):
        fred.fetch_series(offline, "GDP")


def test_api_key_stays_private_and_replay_needs_no_key(tmp_path, responses, monkeypatch, caplog):
    queue, calls, _ = responses
    key = "private-test-key"
    monkeypatch.setenv("FRED_API_KEY", key)
    queue.extend([(403, b""), requests.Timeout("api_key=" + key), (200, json.dumps(API).encode())])
    store = RawStore(tmp_path)
    live = fred.fetch_series(store, "GDP")
    pd.testing.assert_series_equal(live, fred.parse_csv(CSV, "GDP"))
    assert calls[1][0] == fred.API_URL and calls[1][1]["api_key"] == key
    assert "api_key" not in calls[0][1]
    store.save_manifest()
    assert key not in caplog.text
    assert all(key.encode() not in f.read_bytes() for f in tmp_path.iterdir())
    monkeypatch.delenv("FRED_API_KEY")
    pd.testing.assert_series_equal(fred.fetch_series(RawStore(tmp_path, offline=True), "GDP"), live)


@pytest.mark.parametrize("bad", [b"Access denied", TABLE.replace(b"GDP", b"CP"),
                                 TABLE.split(b"<div")[0], TABLE.replace(b"2.50", b"invalid")])
def test_no_stale_fallback(tmp_path, responses, bad):
    queue, _, _ = responses
    (tmp_path / "fred_GDP.csv").write_bytes(CSV)
    queue.extend([(403, b""), (200, bad)])
    with pytest.raises(http.FetchError, match="all configured sources failed"):
        fred.fetch_series(RawStore(tmp_path), "GDP")


def test_partial_api_and_invalid_csv_use_table(tmp_path, monkeypatch, responses):
    monkeypatch.setenv("FRED_API_KEY", "test-key")
    queue, calls, _ = responses
    queue.extend([(200, b"blocked"), (200, json.dumps(dict(API, count=4)).encode()), (200, TABLE)])
    store = RawStore(tmp_path)
    fred.fetch_series(store, "GDP")
    assert list(store.manifest) == ["fred_GDP.html"]
    assert "api_key" not in calls[-1][1]


def test_echoed_key_never_written(tmp_path, monkeypatch, responses):
    monkeypatch.setenv("FRED_API_KEY", "private-test-key")
    queue, _, _ = responses
    queue.extend([(403, b""), (200, b"bad request api_key=private-test-key"), (200, TABLE)])
    fred.fetch_series(RawStore(tmp_path), "GDP")
    assert not (tmp_path / "fred_GDP.json").exists()
