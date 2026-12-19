import numpy as np
import pandas as pd

from tcd.config import EngineConfig, PromotionRule, V3_DESIGN_DATE
from tcd.promotion import evaluate, refresh_gaps, spec_fingerprint


def test_frozen_fingerprint_matches_current_spec():
    """Fails if any v3-relevant code or config changed without resetting the design date."""
    c = EngineConfig()
    assert spec_fingerprint(c.tilt_grid, c.features, c.backtest) == c.promotion.spec_fingerprint


def _run(n_post, v3_edge=0.004, fp_ok=True, gap=1):
    design_end = pd.Timestamp(V3_DESIGN_DATE) + pd.offsets.MonthEnd(0)
    dates = pd.date_range("2000-01-31", design_end + pd.offsets.MonthEnd(n_post), freq="ME")
    rng = np.random.default_rng(0)
    bh = rng.normal(0.008, 0.06, len(dates))
    v3 = 0.7 * bh + v3_edge
    rule = PromotionRule(spec_fingerprint="abc")
    return evaluate(dates=dates, v3_ret=v3, bh_ret=bh, safe=np.full(len(dates), 0.002),
                    full_v3_sharpe=0.46, full_bh_sharpe=0.39, design_date=V3_DESIGN_DATE, rule=rule,
                    current_fingerprint="abc" if fp_ok else "zzz", max_gap_days=gap)


def test_states():
    assert _run(0)["state"] == "collecting" and _run(0)["first_month"] == "2027-01"
    assert _run(0)["earliest_decision_after"] == "2028-12"
    assert _run(0)["retire_after"] == "2029-12"
    assert _run(0)["months"] == 0
    assert _run(1)["months"] == 1
    assert _run(24)["state"] == "eligible"
    assert _run(24, v3_edge=-0.01)["state"] == "not_met"
    assert _run(36, v3_edge=-0.01)["state"] == "retire"
    assert _run(30, fp_ok=False)["state"] == "invalid"
    assert _run(24, gap=10)["state"] == "not_met"


def test_refresh_gaps(tmp_path):
    h = tmp_path / "history.csv"
    h.write_text("run_at\n20261201T221500Z\n20261202T221500Z\n20261212T221500Z\n")
    assert refresh_gaps(h, pd.Timestamp("2026-11-23"), pd.Timestamp("2026-12-13")) == 10
    assert refresh_gaps(tmp_path / "missing.csv", pd.Timestamp("2026-11-23"), pd.Timestamp("2026-12-13")) is None


def test_missing_evidence_is_undetermined_not_failed():
    import numpy as np
    import pandas as pd
    from tcd.config import PromotionRule
    from tcd.promotion import evaluate
    rule = PromotionRule()
    dates = pd.date_range("2027-01-31", periods=30, freq="ME")
    r = np.full(30, 0.01) + np.linspace(-0.001, 0.001, 30)
    out = evaluate(dates=dates, v3_ret=r * 1.2, bh_ret=r, safe=np.zeros(30), rule=rule, design_date=V3_DESIGN_DATE,
                   full_v3_sharpe=1.0, full_bh_sharpe=0.5, current_fingerprint=rule.spec_fingerprint, max_gap_days=None)
    assert out["state"] == "undetermined", out["state"]


def test_undetermined_still_retires_at_the_deadline():
    import numpy as np
    import pandas as pd
    from tcd.config import PromotionRule
    from tcd.promotion import evaluate
    rule = PromotionRule()
    dates = pd.date_range("2027-01-31", periods=40, freq="ME")
    r = np.full(40, 0.01) + np.linspace(-0.001, 0.001, 40)
    out = evaluate(dates=dates, v3_ret=r * 1.2, bh_ret=r, safe=np.zeros(40), rule=rule, design_date=V3_DESIGN_DATE,
                   full_v3_sharpe=1.0, full_bh_sharpe=0.5, current_fingerprint=rule.spec_fingerprint, max_gap_days=None)
    assert out["state"] == "retire"


def test_c6_initial_gap_and_threshold(tmp_path):
    h = tmp_path / "history.csv"
    h.write_text("run_at\n20261218T221500Z\n20270201T221500Z\n")
    start = pd.Timestamp(V3_DESIGN_DATE)
    for elapsed in (0, 7, 8, 14):
        gap = refresh_gaps(h, start, start + pd.Timedelta(days=elapsed, hours=23))
        assert gap == elapsed
        assert _run(24, gap=gap)["criteria"][-1]["pass"] is (elapsed <= 7)


def test_c6_first_interval_and_current_run(tmp_path):
    h = tmp_path / "history.csv"
    h.write_text("run_at\n20261229T221500Z\n20261229T231500Z\n20261230T221500Z\n")
    start = pd.Timestamp(V3_DESIGN_DATE)
    assert refresh_gaps(h, start, pd.Timestamp("2026-12-31")) == 10
    assert refresh_gaps(h, start, pd.Timestamp("2027-01-12")) == 13
    assert refresh_gaps(h, start, start - pd.Timedelta(days=1)) is None
