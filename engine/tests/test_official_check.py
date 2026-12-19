import json

import pandas as pd
import pytest

from tcd.official_check import OfficialConfig, compare
from tcd.sources import twofficial as tw
from tcd.sources.http import FetchError


def test_roc_date_and_venue():
    assert tw.roc_date("115/11/02") == pd.Timestamp("2026-11-02")
    assert tw.venue("2330.TW") == "TWSE" and tw.venue("3324.TWO") == "TPEx" and tw.venue("AAPL") is None
    with pytest.raises(ValueError):
        tw.roc_date("2026-11-02")


def test_parse_twse_and_tpex():
    twse = {"stat": "OK", "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌價差", "成交筆數", "註記"],
            "data": [["115/11/02", "1", "1", "2,310.00", "2,345.00", "2,310.00", "2,330.00", "-40.00", "1", ""],
                     ["115/11/03", "0", "0", "--", "--", "--", "--", " 0.00", "0", ""]]}
    s = tw.parse_twse(json.dumps(twse).encode())
    assert s[pd.Timestamp("2026-11-02")] == 2330.0 and s[pd.Timestamp("2026-11-03")] is None
    tpex = {"tables": [{"data": [["115/11/02", "4,696", "6,419,093", "1,280.00", "1,430.00", "1,280.00", "1,395.00", "65.00", "7,622"]]}]}
    assert tw.parse_tpex(json.dumps(tpex).encode())[pd.Timestamp("2026-11-02")] == 1395.0
    with pytest.raises(FetchError):
        tw.parse_twse(json.dumps({"stat": "查詢日期大於今日"}).encode())
    with pytest.raises(FetchError):
        tw.parse_twse(b"<html>blocked</html>")
    assert tw.parse_twse(json.dumps({"stat": "很抱歉，沒有符合條件的資料!"}).encode()).empty


def test_compare_categories():
    d = pd.bdate_range("2026-11-02", periods=6)
    official = pd.Series({d[0]: 100.0, d[1]: 101.0, d[2]: None, d[3]: 103.0, d[4]: 104.0}, dtype=object)
    yahoo = pd.Series([100.0, 101.0, 101.0, 110.0, 104.0, 105.0], index=d)  # d2 stale bar, d3 wrong, d5 not yet official
    yahoo = yahoo.drop(d[4]).reindex(d.delete(4))
    official[d[4]] = 104.0
    r = compare(yahoo, official, OfficialConfig())
    assert r["status"] == "warn"
    assert r["n_mismatch"] == 1 and r["mismatches"][0]["date"] == str(d[3].date())
    assert r["extra"] == [str(d[2].date())] and r["missing"] == [str(d[4].date())]
    assert r["not_yet"] == [str(d[5].date())]
    ok = compare(pd.Series([100.0, 101.0], index=d[:2]), pd.Series({d[0]: 100.0, d[1]: 101.2}, dtype=object), OfficialConfig())
    assert ok["status"] == "ok" and ok["compared"] == 2


def test_parse_nasdaq():
    from tcd.sources import nasdaq
    raw = {"data": {"symbol": "ORCL", "tradesTable": {"rows": [
        {"date": "11/20/2026", "close": "$101.19"}, {"date": "11/19/2026", "close": "$1,110.57"}]}}}
    s = nasdaq.parse(json.dumps(raw).encode(), "ORCL")
    assert list(s.index) == [pd.Timestamp("2026-11-19"), pd.Timestamp("2026-11-20")]
    assert s[pd.Timestamp("2026-11-19")] == 1110.57
    with pytest.raises(FetchError):
        nasdaq.parse(json.dumps({"data": None, "status": {"rCode": 400, "bCodeMessage": [{"errorMessage": "x"}]}}).encode(), "X")
    with pytest.raises(FetchError):
        nasdaq.parse(b"<html>", "X")


def test_merge_keeps_other_market():
    from tcd.official_check import merge
    wl = {"stocks": [{"symbol": "A", "market": "US"}, {"symbol": "B", "market": "TW"}]}
    existing = {"as_of": "t0", "stocks": {"B": {"status": "warn"}}}  # older file: no market fields, no stamps
    new = {"stocks": {"A": {"market": "US", "status": "ok"}}, "updated": {"US": "t1"}}
    m = merge(existing, new, ("US",), wl)
    assert list(m["stocks"]) == ["A", "B"] and m["stocks"]["B"]["market"] == "TW"
    assert m["summary_by_market"] == {"US": {"ok": 1}, "TW": {"warn": 1}}
    assert m["updated"] == {"TW": "t0", "US": "t1"}
    m2 = merge(m, {"stocks": {"B": {"market": "TW", "status": "ok"}}, "updated": {"TW": "t2"}}, ("TW",), wl)
    assert m2["stocks"]["A"]["status"] == "ok" and m2["stocks"]["B"]["status"] == "ok"


def test_merge_keeps_last_good_row_when_source_is_down():
    from tcd.official_check import merge
    wl = {"stocks": [{"symbol": "B", "market": "TW"}]}
    good = {"stocks": {"B": {"market": "TW", "status": "warn", "extra": ["2026-10-23"]}}, "updated": {"TW": "t0"}}
    down = {"stocks": {"B": {"market": "TW", "status": "unavailable", "reason": "HTTP 307"}}, "updated": {"TW": "t1"}}
    m = merge(good, down, ("TW",), wl)
    b = m["stocks"]["B"]
    assert b["status"] == "warn" and b["extra"] == ["2026-10-23"] and b["stale"] is True and b["last_error"] == "HTTP 307"
    assert m["updated"] == {"TW": "t0"}  # nothing was checked: stamp not advanced


def test_unresponsive_source_is_skipped_after_consecutive_failures(monkeypatch, tmp_path):
    """A source that keeps timing out must not hold the refresh for every name."""
    from tcd import official_check as oc
    from tcd.sources.store import RawStore

    calls = []

    def fetch_us(s, last, store, cfg, pace):
        calls.append(s)
        if s == "OK1":
            return pd.Series({last: 1.0}), None
        return None, "ReadTimeout"

    monkeypatch.setitem(oc.FETCH, "US", fetch_us)
    names = ["OK1", "BAD1", "BAD2", "BAD3", "BAD4"]
    wl = {"stocks": [{"symbol": s, "market": "US"} for s in names]}
    day = pd.Timestamp("2026-12-18")
    prices = {s: pd.DataFrame({"close": [1.0]}, index=[day]) for s in names}
    out = oc.run(prices, wl, RawStore(tmp_path, offline=True), "20261219T000000Z",
                 cfg=OfficialConfig(pause_s=0, backoff_s=0), markets=("US",))
    assert calls == ["OK1", "BAD1", "BAD2"]
    assert out["stocks"]["OK1"]["status"] == "ok"
    assert all(out["stocks"][s]["status"] == "unavailable" for s in names[1:])
    assert out["stocks"]["BAD3"]["reason"].startswith("skipped")


def test_a_success_resets_the_failure_count(monkeypatch, tmp_path):
    from tcd import official_check as oc
    from tcd.sources.store import RawStore

    calls = []

    def fetch_us(s, last, store, cfg, pace):
        calls.append(s)
        return (pd.Series({last: 1.0}), None) if s.startswith("OK") else (None, "HTTP 429")

    monkeypatch.setitem(oc.FETCH, "US", fetch_us)
    names = ["BAD1", "OK1", "BAD2", "OK2"]
    wl = {"stocks": [{"symbol": s, "market": "US"} for s in names]}
    day = pd.Timestamp("2026-12-18")
    prices = {s: pd.DataFrame({"close": [1.0]}, index=[day]) for s in names}
    oc.run(prices, wl, RawStore(tmp_path, offline=True), "20261219T000000Z",
           cfg=OfficialConfig(pause_s=0, backoff_s=0), markets=("US",))
    assert calls == names
