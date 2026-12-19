"""Offline checks for the isolated macro revision experiment."""

import numpy as np
import pandas as pd
import pytest

from research import alfred as a
from tcd.config import EngineConfig
from tcd.sources.store import RawStore


def test_exact_vintage_selection_and_ragged_edges():
    days = pd.to_datetime(["2000-06-30", "2000-09-30"])
    raw = (b"observation_date,CP_20000630,CP_20000930\n"
           b"2000-01-01,11,12\n2000-04-01,,14\n")
    vintages = a.parse_batch(raw, "CP", days)
    assert vintages[days[0]].tolist() == [11]
    assert vintages[days[1]].tolist() == [12, 14]
    with pytest.raises(ValueError, match="headers"):
        a.parse_batch(raw, "CP", days[::-1])


@pytest.mark.parametrize("rows", [
    "1999-01-01,1\n1999-07-01,2", "2000-07-01,2", "2000-01-01,",
    "1999-04-01,1\n1999-04-01,2", "1999-02-01,1", "2000-01-01,inf",
])
def test_bad_quarters_fail_closed(rows):
    with pytest.raises(ValueError):
        a.parse_batch(("observation_date,GDP_20000630\n" + rows).encode(), "GDP",
                      [pd.Timestamp("2000-06-30")])


def test_offline_requires_the_archived_bytes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from tcd.sources import http
    raw = b"observation_date,GDP_20000630\n2000-01-01,10\n"
    monkeypatch.setattr(http, "get", lambda *args, **kw: SimpleNamespace(content=raw))
    monkeypatch.setattr(a.time, "sleep", lambda _: None)
    day = pd.Timestamp("2000-06-30")
    store = RawStore(tmp_path)
    a.fetch(store, "GDP", [day])
    store.save_manifest()
    monkeypatch.setattr(http, "get", lambda *args, **kw: pytest.fail("unexpected request"))
    replay = RawStore(tmp_path, offline=True)
    assert a.fetch(replay, "GDP", [day])[day].iloc[0] == 10
    next(tmp_path.glob("*.csv")).write_bytes(raw.replace(b",10", b",11"))
    with pytest.raises(ValueError, match="hash"):
        a.fetch(replay, "GDP", [day])


def fixture():
    cfg = EngineConfig()
    months = pd.date_range("1985-10-31", "1993-02-28", freq="ME")
    panel = pd.DataFrame(index=months)
    panel["partial"] = months == months[-1]
    panel["earn_src"] = "FRED"
    panel["capex_src"] = "SEC"
    panel["capex_z"] = 1.
    panel["earn_score"] = 0.
    dates = pd.date_range("1984-01-01", "1992-10-01", freq="QS")
    cp = pd.Series(100 + np.arange(len(dates)) ** 1.5, index=dates)
    snapshot = pd.Timestamp("1993-02-15")
    books = {"CP": {snapshot: cp}, "GDP": {snapshot: cp}, a.IT: {snapshot: cp}}
    for day in months[-3:-1]:
        books["CP"][day] = cp.iloc[:-1].copy()
        panel.at[day, "earn_score"] = round(a.score(cp, months[months <= day], "earn", cfg.features), 6)
    return panel, books, snapshot, cfg


def test_no_future_revision_or_partial_month_leakage():
    panel, books, snapshot, cfg = fixture()
    original = panel.copy()
    early, later, partial = panel.index[-3:]
    books["CP"][later].iloc[-1] *= 1.2
    frames = a.scenarios(panel, books, snapshot, cfg)
    pd.testing.assert_frame_equal(original, panel)
    assert frames["vintage"].at[early, "earn_score"] == frames["matched"].at[early, "earn_score"]
    assert frames["vintage"].at[later, "earn_score"] != frames["matched"].at[later, "earn_score"]
    for frame in frames.values():
        assert frame.at[partial, "earn_score"] == 0
        pd.testing.assert_series_equal(frame.capex_z, original.capex_z)


def test_timing_is_separate_from_revisions():
    panel, books, snapshot, cfg = fixture()
    day = panel.index[-2]
    books["CP"][day] = books["CP"][snapshot].copy()
    frames = a.scenarios(panel, books, snapshot, cfg)
    assert frames["matched"].at[day, "earn_score"] == frames["vintage"].at[day, "earn_score"]
    assert frames["released"].at[day, "earn_score"] != frames["vintage"].at[day, "earn_score"]
    panel.at[day, "earn_score"] += 0.01
    with pytest.raises(ValueError, match="snapshot differs"):
        a.scenarios(panel, books, snapshot, cfg)


def test_only_joint_capex_vintages_are_eligible():
    months = pd.date_range("2013-01-31", "2013-04-30", freq="ME")
    panel = pd.DataFrame({"capex_src": ["FRED"] * 3 + ["SEC"], "earn_src": "SEC",
                          "partial": False}, index=months)
    earn, cap, paired = a.windows(panel, EngineConfig())
    assert earn.empty and len(cap) == 3
    assert paired.equals(months[1:3])


def test_matched_control_uses_only_quarters_available_at_decision():
    panel, books, snapshot, cfg = fixture()
    day = panel.index[-2]
    books["CP"][day] = books["CP"][snapshot].iloc[:-2].copy()
    out = a.scenarios(panel, books, snapshot, cfg)
    assert out["matched"].at[day, "earn_score"] == out["vintage"].at[day, "earn_score"]
    assert out["matched"].at[day, "earn_score"] != panel.at[day, "earn_score"]


def test_capex_uses_same_vintage_for_both_sides_and_preserves_sec():
    cfg = EngineConfig()
    months = pd.date_range("2000-01-31", "2013-03-31", freq="ME")
    day, snapshot = months[-2:]
    panel = pd.DataFrame({"capex_src": "SEC", "earn_src": "SEC", "capex_z": 0.,
                          "val_z": 0.5, "overheat_score": 0.25, "partial": False}, index=months)
    panel.at[day, "capex_src"] = "FRED"
    dates = pd.date_range("1999-01-01", "2012-10-01", freq="QS")
    it = pd.Series(np.arange(len(dates)) + 100., index=dates)
    gdp = pd.Series(1000., index=dates)
    books = {a.IT: {day: it.copy(), snapshot: it}, "GDP": {day: gdp.copy(), snapshot: gdp},
             "CP": {snapshot: it}}
    panel.at[day, "capex_z"] = a.score(it / gdp, months[:-1], "capex", cfg.features)
    books[a.IT][day].iloc[-2] *= 1.5
    books["GDP"][day].iloc[-2] *= 2
    out = a.scenarios(panel, books, snapshot, cfg)
    expected = a.score(books[a.IT][day] / books["GDP"][day], months[:-1], "capex", cfg.features)
    assert out["vintage"].at[day, "capex_z"] == pytest.approx(expected, abs=1e-6)
    assert out["vintage"].at[day, "overheat_score"] == pytest.approx((expected + 0.5) / 2, abs=1e-6)
    assert out["vintage"].at[snapshot, "overheat_score"] == 0.25
    assert out["earn_only"].at[day, "capex_z"] == pytest.approx(panel.at[day, "capex_z"])
