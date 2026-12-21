"""Command-line entry point.

    python -m tcd refresh --out ../data            # fetch + compute + export
    python -m tcd refresh --offline --out ../data  # reuse cached raw files
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import __version__, execution_ledger, holdout, next_open
from .config import EngineConfig
from .export import build_series, write_all
from .features import build_panel
from .fetch import fetch_all
from .quality import DataQualityError, enforce, run_checks
from . import promotion
from .cross_market import fetch_markets, run_cross_market
from .light import build_light
from .export import clean
from .sources.http import redact
from . import alerts, close_fill, exposure, feed, ledger, market_ledger, official_check, tw_calendar
from .sources.store import RawStore
from .stocks import StockConfig, fetch_prices as fetch_stock_prices, load_watchlist, merge_stocks, run_stocks
from .risk_model import run_risk
from .short_risk import run_short_risk
from .signal_study import run_study
from .sources.http import FetchError
from .status import build_candidate_status, build_scenarios, build_status
from dataclasses import replace

from .backtest import metrics
from .config import V3_DESIGN_DATE
from .validation import _pick, fixed_rv63, full_validation, prepare, tilt_spec, valuation_comparison

log = logging.getLogger("tcd")


def _raw_archive(scope: str) -> dict | None:
    """Where this run's raw inputs are archived (private R2 bucket, written by
    tools/archive_raw.py after the refresh; blobs/<sha256>.gz per manifest hash).
    The index key is deterministic, so it can be published before the upload;
    whether the upload succeeded is reported by the workflow (raw-archive issue)."""
    run_id, attempt = os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    if not run_id or not os.environ.get("RAW_ARCHIVE_ENABLED"):
        return None
    return {"store": "r2 (private)", "index": f"runs/{run_id}-{attempt}-{scope}.json",
            "blobs": "blobs/<sha256>.gz", "restore": "engine/tools/restore_raw.py"}


def _git_sha() -> str | None:
    """Commit of the code actually checked out (GITHUB_SHA names the triggering
    ref, which differs for manual runs from another branch or delayed runs)."""
    try:
        import subprocess
        r = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return os.environ.get("GITHUB_SHA", "")[:12] or None


def _issue(issues: list, component: str, exc: Exception) -> None:
    """Record a failure of a report-only block (published in health.json)."""
    msg = redact(f"{type(exc).__name__}: {exc}")[:300]
    issues.append({"component": component, "error": msg})
    log.error("%s failed (published as a report issue): %s", component, msg)


def _holdout(bt, wf, bcfg, issues: list) -> dict | None:
    """Report-only holdout table: a failure is published as an issue and never
    blocks the refresh (validation.html then shows the tracker as missing)."""
    try:
        return holdout.comparison(bt, wf, bcfg)
    except Exception as exc:  # noqa: BLE001 - report-only block
        _issue(issues, "holdout", exc)
        return None


def _next_open(bt, wf, bcfg, raw, cache, issues):
    try:
        return next_open.comparison(bt, wf, bcfg, raw, cache)
    except Exception as exc:  # report-only, independent of the standard holdout
        _issue(issues, "next_open", exc)
        return None


def session_in_progress(market: str, last_bar: pd.Timestamp, now_utc: datetime) -> bool:
    """True when the latest daily bar is still being traded (its close is not
    final), e.g. a manual run during the US or Taiwan session."""
    return not ledger.bar_is_final(market, str(pd.Timestamp(last_bar).date()), now_utc)


def final_vix(vix: pd.Series, now_utc: datetime) -> pd.Series:
    """Drop VIX bars whose US session has not closed. ^VIX quotes before the US open
    (and during the session), so a run at e.g. 11:40 UTC would otherwise carry an
    unfinished same-day value into the provisional signals while ^NDX/XLK still end
    the day before. Same rule as the range feed (feed.py) and the forecast ledgers."""
    if not len(vix):
        return vix
    keep = [ledger.bar_is_final("US", str(pd.Timestamp(d).date()), now_utc) for d in vix.index]
    dropped = len(vix) - sum(keep)
    if dropped:
        log.info("VIX: %d unfinished bar(s) left out (last %s)", dropped, pd.Timestamp(vix.index[-1]).date())
    return vix[keep]


def refresh(args: argparse.Namespace) -> int:
    cfg = EngineConfig()
    issues: list[dict] = []  # failures of report-only blocks; the core model is fail-closed
    t0 = time.time()
    now = datetime.now(timezone.utc)
    run_date = pd.Timestamp(args.run_date) if args.run_date else pd.Timestamp(now.date())
    as_of = now.strftime("%Y%m%dT%H%M%SZ")

    log.info("fetching raw data (offline=%s) into %s", args.offline, args.cache)
    close_fill.reset()
    raw = fetch_all(Path(args.cache), cfg, offline=args.offline)
    last_bar = raw.ndx.index.max()
    if session_in_progress("US", last_bar, now) and not args.allow_intraday:
        # Publishing now would show (and model) an unfinished day until the next
        # run. Nothing is written; the job ends normally (no commit, no alert).
        log.warning("US session in progress (last bar %s is not final): nothing written. "
                    "Re-run after the close, or pass --allow-intraday.", last_bar.date())
        return 0
    if not args.allow_intraday:
        raw.vix = final_vix(raw.vix, now)  # only closed sessions, like ^NDX/XLK and the range feed
    log.info("building PIT monthly panel")
    panel = build_panel(raw, cfg.features)
    bt = prepare(panel, cfg.backtest)

    checks = run_checks(raw, panel, bt, run_date,
                        max_staleness_days=10_000 if args.allow_stale else args.max_staleness_days)
    for c in checks:
        (log.warning if c.status != "PASS" else log.info)("DQ %-22s %s  %s", c.name, c.status, c.detail)
    enforce(checks)

    complete = panel[~panel["partial"].astype(bool)]
    panel_end = complete.index[-1]
    live_year = (panel_end + pd.offsets.MonthEnd(1)).year
    log.info("nested walk-forward over %d configs (live year %d)", len(cfg.grid), live_year)
    vrun = full_validation(bt, cfg.grid, cfg.backtest, live_year)
    params = vrun.wf.live_params

    alt_mode = "price_ext" if cfg.features.valuation == "pe" else "pe"
    alt_panel = build_panel(raw, replace(cfg.features, valuation=alt_mode))
    vrun.report["valuation_comparison"] = valuation_comparison(
        {cfg.features.valuation: panel, alt_mode: alt_panel}, cfg.grid, cfg.backtest, live_year)

    log.info("v3 candidate: nested walk-forward over %d configs", len(cfg.tilt_grid))
    vrun3 = full_validation(bt, tilt_spec(cfg.tilt_grid), cfg.backtest, live_year)
    design_end = pd.Timestamp(V3_DESIGN_DATE) + pd.offsets.MonthEnd(0)
    post = vrun3.wf.dates > design_end
    since_design = None
    if post.sum() >= 1:
        safe_post = bt.safe[bt.dates > design_end]
        bh_post = vrun3.bh.ret[post]
        since_design = {"months": int(post.sum()),
                        "v3": _pick(metrics(vrun3.wf.sim.ret[post], safe_post)) if post.sum() >= 2 else
                              {"period_return": float(vrun3.wf.sim.ret[post][0])},
                        "bh": _pick(metrics(bh_post, safe_post)) if post.sum() >= 2 else {"period_return": float(bh_post[0])}}
    oos_mask = bt.dates >= vrun3.wf.dates[0]
    promo = promotion.evaluate(
        dates=vrun3.wf.dates, v3_ret=vrun3.wf.sim.ret, bh_ret=vrun3.bh.ret, safe=bt.safe[oos_mask],
        full_v3_sharpe=vrun3.report["oos"]["sharpe"], full_bh_sharpe=vrun3.report["bh"]["sharpe"],
        design_date=V3_DESIGN_DATE, rule=cfg.promotion,
        current_fingerprint=promotion.spec_fingerprint(cfg.tilt_grid, cfg.features, cfg.backtest),
        max_gap_days=promotion.refresh_gaps(Path(args.out) / "history.csv",
                                            pd.Timestamp(V3_DESIGN_DATE), pd.Timestamp(now.date())),
    )
    log.info("v3 promotion rule: %s - %s", promo["state"], promo["note"])
    # Weight in force now = v3 target at the last complete month (lag-1, after band).
    cand_now = float(vrun3.wf.target[-1])

    status = build_status(panel, params, live_year)
    status["candidate"] = build_candidate_status(panel, vrun3.wf.live_params, live_year, cand_now,
                                                 V3_DESIGN_DATE, since_design)
    status["candidate"]["promotion"] = {"state": promo["state"], "note": promo["note"], "months": promo["months"],
                                        "earliest_decision_after": promo["earliest_decision_after"]}
    git_sha = _git_sha()
    meta = {
        "as_of": as_of,
        "DATA_SOURCE": "REAL",
        "data_source": "REAL",
        "engine_version": __version__,
        "git_sha": git_sha,
        "n_months": int(len(vrun.wf.dates)),
        "panel_start": str(vrun.wf.dates[0].date()),
    }
    status = {**meta, **status, "metrics": vrun.report["oos"],
              "metrics_basis": "nested walk-forward out-of-sample",
              "snapshot_label": "Live - refreshed daily"}
    scenarios = {**meta, "panel_end": status["panel_end"], "regime": status["regime"],
                 "signals": status["signals"], "weights": status["weights"],
                 **build_scenarios(status, params), "snapshot_label": "Live - rule-based brief"}

    m2, m3 = vrun.report["oos"], vrun3.report["oos"]
    validation = {**meta, **vrun.report, "config": cfg.to_dict(),
                  "candidate": {**vrun3.report, "design_date": V3_DESIGN_DATE, "since_design": since_design,
                                "promotion": promo},
                  "holdout": _holdout(bt, vrun3.wf, cfg.backtest, issues),
                  "next_open": _next_open(bt, vrun3.wf, cfg.backtest, raw, Path(args.cache), issues),
                  "model_comparison": [
                      {"model": "regime_v2", "label": "v2 regime (live)", **m2},
                      {"model": "tilt_v3", "label": "v3 tilt + vol target (candidate)", **m3},
                      {"model": "buy_hold", "label": "Buy & hold", **vrun.report["bh"]},
                      {"model": "vol_matched_bh_v3", "label": "Vol-matched B&H (to v3, ex-post)", **vrun3.report["vol_matched_bh"]},
                      *fixed_rv63(bt, cfg.backtest),
                  ]}
    validation["refresh_run_id"] = os.environ.get("GITHUB_RUN_ID")
    validation["execution_ledger"] = None
    try:
        book = execution_ledger.build(
            bt, vrun3.wf, cfg.backtest, raw, Path(args.cache), validation)
        book["as_of"] = as_of
        digest = None
        if not args.offline and _raw_archive("full"):
            private = Path(args.cache) / "execution_ledger.json"
            _write_json_atomic(private, book)
            digest = hashlib.sha256(private.read_bytes()).hexdigest()
        validation["execution_ledger"] = execution_ledger.public_view(book, digest)
    except Exception as exc:  # independent audit must not change either portfolio
        _issue(issues, "execution_ledger", exc)
    last_obs = pd.Timestamp(panel.attrs["last_obs"])
    health = {
        "ok": True,
        "mode": "offline" if args.offline else "live",
        "allow_stale": bool(args.allow_stale),
        "as_of": as_of,
        "run_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "engine_version": __version__,
        "git_sha": git_sha,
        "panel_end": status["panel_end"],
        "data_through": str(last_obs.date()),
        "runtime_s": round(time.time() - t0, 1),
        "checks": [c.to_dict() for c in checks],
        "sources": {
            "XLK": str(raw.xlk.index.max().date()),
            "^NDX": str(raw.ndx.index.max().date()),
            "VIX": str(raw.vix.index.max().date()),
            **{f"FRED {k}": str(v.index.max().date()) for k, v in raw.fred.items()},
            **{f"SEC {t}": str(f["capex"]["filed"].max().date()) for t, f in raw.sec_facts.items() if not f["capex"].empty},
        },
        "raw_manifest": raw.manifest,
        "label": ("Offline re-run from cached data" if args.offline else "Live - GitHub Actions daily refresh")
                 + (" (staleness gate relaxed)" if args.allow_stale else ""),
        "report_issues": issues,  # filled below; the list object is shared
        "raw_archive": _raw_archive("full"),
    }
    prov = status.get("provisional") or {}
    history_row = {
        "run_at": as_of,
        "panel_end": status["panel_end"],
        "regime": status["regime"]["label"],
        "executed_weight": status["weights"]["executed_weight"],
        "provisional_month": prov.get("month"),
        "provisional_regime": (prov.get("regime") or {}).get("label"),
        "provisional_weight": prov.get("next_month_weight_if_month_ended_today"),
        "vix": (prov.get("signals") or status["signals"])["vix"],
        "overheat_score": (prov.get("signals") or status["signals"])["overheat_score"],
        "earn_score": (prov.get("signals") or status["signals"])["earn_score"],
        "oos_sharpe": round(vrun.report["oos"]["sharpe"], 4),
        "v3_weight": round(status["candidate"]["executed_weight"], 4),
        "v3_month_end_weight": round(status["candidate"]["month_end"]["weight"], 4),
        "git_sha": git_sha,
    }
    for k in ("vix", "overheat_score", "earn_score"):
        if history_row[k] is not None:
            history_row[k] = round(history_row[k], 4)

    # Out-of-domain test of the frozen v3 design (pre-registered; report only).
    # A fetch problem here must not block the daily refresh.
    cross = None
    mprices: dict = {}  # cross-market prices, also used by the VaR panel
    try:
        mprices, mmanifest, mwarn = fetch_markets(Path(args.cache), args.offline, cfg.fetch.timeout_s, cfg.fetch.retries)
        cross = {**meta, **run_cross_market(mprices, raw.vix, raw.fred["tbill_3m"], panel, cfg.features, cfg.backtest, cfg.tilt_grid),
                 "fetch_warnings": mwarn, "raw_manifest": mmanifest}
        log.info("cross-market v3 test: overall_pass=%s (%s)", cross["verdict"]["overall_pass"], cross["verdict"]["C1"]["detail"])
    except Exception as exc:  # noqa: BLE001 - report-only block
        _issue(issues, "cross_market", exc)

    # Per-stock risk monitoring (report only; never blocks the refresh).
    stocks = stocks_fresh = stocks_prices = None
    try:
        wl = load_watchlist()
        syms = [x["symbol"] for x in wl["stocks"]] + [b for b in wl["benchmarks"].values() if b != "^NDX"]
        sprices, smanifest, swarn = fetch_stock_prices(Path(args.cache), args.offline, cfg.fetch.timeout_s, cfg.fetch.retries,
                                                       syms, already_fetched=set(raw.prices))
        sprices["^NDX"] = raw.ndx
        raw_sprices = sprices  # unmodified Yahoo bars: audited by the second-source check
        sprices, cal = tw_calendar.clean(sprices, wl)
        fresh = {**meta, **run_stocks(sprices, raw, wl), "fetch_warnings": swarn, "raw_manifest": smanifest,
                 "data_cleaning": {"tw_holiday_bars": cal}}
        stocks = merge_stocks(_read_json(Path(args.out) / "stocks.json"), fresh, ("US", "TW"), wl, as_of)
        log.info("stocks: %d analysed, %d verified VaR, skipped %s", len(stocks["stocks"]),
                 sum(r["backtest"]["verified"] for r in stocks["stocks"]), stocks["skipped"])
        stocks_fresh, stocks_prices = fresh["stocks"], sprices
    except Exception as exc:  # noqa: BLE001 - report-only block
        _issue(issues, "stocks", exc)

    signals = {**meta, **run_study(panel)}
    risk = {**meta, **run_risk(panel)}
    risk["short_term"] = run_short_risk(raw)
    primary = risk["targets"][0]
    skill = primary["verdict"].startswith("skillful")
    cur = primary["current"].get("provisional") or primary["current"]["month_end"]
    status["risk"] = {
        "target": primary["label"],
        "verdict": primary["verdict"],
        "headline_source": "model" if skill else "base_rate",
        "headline_p": cur["p"] if skill else primary["current"]["base_rate"],
        "base_rate": primary["current"]["base_rate"],
        "model_p": cur["p"],
        "model_ci90": cur["ci90"],
        "as_of_row": cur["date"],
        "vol_forecast_next_month": (risk["vol_forecast"]["current"].get("provisional")
                                    or risk["vol_forecast"]["current"]["month_end"]),
        "vol_forecast_oos_r2": risk["vol_forecast"]["oos_r2_vs_mean"],
        "short_term": risk["short_term"]["current"],
        "short_term_epu_verdict": risk["short_term"]["epu_verdict"],
    }
    status["light"] = build_light(risk["short_term"]["current"], panel)
    history_row["light"] = status["light"]["level"]
    prev_status = _read_json(Path(args.out) / "status.json")
    prev_review = _read_json(Path(args.out) / "forecast_review_market.json")
    try:  # suggested maximum exposure (display only, section 21)
        status["exposure_cap"] = exposure.current(risk["short_term"]["current"])
        history_row["exposure_cap"] = status["exposure_cap"]["cap"]
    except Exception as exc:  # noqa: BLE001
        _issue(issues, "exposure_cap", exc)
    history_row["p_dd20_12m_model"] = round(cur["p"], 4)
    history_row["vol_fcst_next_month"] = round(status["risk"]["vol_forecast_next_month"]["vol"], 4)
    history_row["var95_1d"] = round(risk["short_term"]["current"]["var95_1d_simple_ret"], 5)
    series = build_series(vrun, panel, as_of, candidate=vrun3)
    # Report-only side outputs run BEFORE the core export so that their failures
    # are recorded in health.json (they never block the core model).
    if stocks_prices is not None:
        err = _official(args, raw_sprices, wl, as_of, cfg)
        if err:
            _issue(issues, "second_source_check", err)
    if stocks_fresh is not None:
        try:  # live forecast ledger + reconciliation
            ledger.update(Path(args.out), stocks_fresh, stocks_prices, ("US", "TW"), as_of,
                          datetime.now(timezone.utc), __version__, StockConfig(), all_rows=stocks["stocks"])
        except Exception as exc:  # noqa: BLE001
            _issue(issues, "forecast_ledger", exc)
    try:  # market-level live forecast ledger (report only)
        from . import var_panel
        pprices = {**mprices, "^NDX": raw.ndx}
        try:
            vp = var_panel.run(pprices)
        except Exception as exc:  # noqa: BLE001 - the panel is report-only
            _issue(issues, "var_panel", exc)
            vp = None
        market_ledger.update(Path(args.out), raw, panel, risk["short_term"]["current"], risk["vol_forecast"]["current"],
                             status["light"].get("level"), as_of, datetime.now(timezone.utc), __version__,
                             challenger=risk["short_term"].get("challenger"), var_panel_fc=vp,
                             panel_returns=var_panel.returns(pprices), cap=status.get("exposure_cap"))
    except Exception as exc:  # noqa: BLE001
        _issue(issues, "market_ledger", exc)
    alerts_out = None
    try:  # risk alerts vs the previously published state (section 21)
        prev_alerts = _read_json(Path(args.out) / "alerts.json")
        ev, astate = alerts.events(prev_status, status["light"], status.get("exposure_cap"), prev_review,
                                   _read_json(Path(args.out) / "forecast_review_market.json"), prev_alerts)
        alerts_out = alerts.merge(prev_alerts, ev, as_of, astate)
    except Exception as exc:  # noqa: BLE001
        _issue(issues, "alerts", exc)
    feed_out = None
    try:  # data feed for the private agent range (report only)
        fprices = {**mprices, **(stocks_prices or {}), "XLK": raw.xlk}
        from .sources import yahoo as _yahoo
        from .sources.store import RawStore
        fx = _yahoo.fetch_daily(RawStore(Path(args.cache), offline=args.offline, timeout=cfg.fetch.timeout_s,
                                         retries=cfg.fetch.retries), feed.FX_SYMBOL)
        full = feed.build(fprices, status, (stocks or {}).get("stocks"), history_row.get("v3_weight"), raw.vix,
                          raw.fred["tbill_3m"], as_of, datetime.now(timezone.utc), fx=fx)
        feed_out = feed.public(full)  # public: summaries only
        fp = Path(args.cache).parent / "range_feed" / "full.json"  # private: uploaded to R2 by the archive step
        fp.parent.mkdir(parents=True, exist_ok=True)
        from .export import clean
        body = json.dumps(clean(full), allow_nan=False, sort_keys=True).encode()
        fp.write_bytes(body)
        health["range_feed"] = {"public": "data/feed.json", "private": "r2:feeds/latest.json",
                                "private_sha256": hashlib.sha256(body).hexdigest()}
    except Exception as exc:  # noqa: BLE001
        _issue(issues, "feed", exc)
    health["close_fills"] = list(close_fill.LOG)  # second-source-checked fills of a missing final close
    health["degraded"] = bool(issues)
    written = write_all(Path(args.out), series=series, status=status, scenarios=scenarios,
                        validation=validation, health=health, panel=panel, history_row=history_row,
                        signals=signals, risk=risk, cross_market=cross, stocks=stocks,
                        alerts=alerts_out, feed=feed_out)
    if issues:
        log.warning("report-only issues: %s", [i["component"] for i in issues])
    log.info("wrote %d files to %s in %.1fs", len(written), args.out, time.time() - t0)
    log.info("v2 regime %s | weight %.2f | OOS Sharpe %.2f | BH Sharpe %.2f",
             status["regime"]["label"], status["weights"]["executed_weight"],
             vrun.report["oos"]["sharpe"], vrun.report["bh"]["sharpe"])
    log.info("v3 candidate weight %.2f | OOS Sharpe %.2f", cand_now, vrun3.report["oos"]["sharpe"])
    return 0


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(clean(obj), indent=1, allow_nan=False, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _official(args, prices: dict, wl: dict, as_of: str, cfg: EngineConfig,
              markets: tuple[str, ...] = ("US", "TW")) -> Exception | None:
    """Second-source close check: TW vs TWSE / TPEx, US vs Nasdaq, Twelve Data or Stock Analysis (report only,
    never blocks). Returns the problem to report, if any."""
    try:
        store = RawStore(Path(args.cache) / "official", offline=args.offline, timeout=cfg.fetch.timeout_s, retries=1)
        fresh = official_check.run(prices, wl, store, as_of, markets=markets)
        path = Path(args.out) / "official_check.json"
        res = official_check.merge(_read_json(path), fresh, markets, wl)
        _write_json_atomic(path, res)
        log.info("second-source close check %s: %s", "/".join(markets), res["summary_by_market"])
        down = [m for m in markets
                if [v for v in fresh["stocks"].values() if v["market"] == m]
                and all(v["status"] == "unavailable" for v in fresh["stocks"].values() if v["market"] == m)]
        if down:
            return RuntimeError(f"second source unavailable for {', '.join(down)}; previous results kept and marked stale")
    except Exception as exc:  # noqa: BLE001
        return exc
    return None


def stocks_refresh(args: argparse.Namespace) -> int:
    """Refresh only the stocks of one market (e.g. Taiwan after its close) and
    merge them into data/stocks.json; everything else is left untouched."""
    now = datetime.now(timezone.utc)
    as_of = now.strftime("%Y%m%dT%H%M%SZ")
    markets = (args.market,)
    wl = load_watchlist()
    syms = [x["symbol"] for x in wl["stocks"] if x["market"] in markets] + [wl["benchmarks"][m] for m in markets]
    cfg = EngineConfig()
    prices, manifest, warns = fetch_stock_prices(Path(args.cache), args.offline, cfg.fetch.timeout_s, cfg.fetch.retries, syms)
    bench_px = prices.get(wl["benchmarks"][args.market])
    if bench_px is not None and not args.allow_intraday and \
            session_in_progress(args.market, bench_px["close"].dropna().index.max(), now):
        log.warning("%s session in progress: nothing written. Re-run after the close, or pass --allow-intraday.",
                    args.market)
        return 0
    for w in warns:
        log.warning("fetch: %s", w)
    raw_prices = prices
    cal = None
    if "TW" in markets:
        prices, cal = tw_calendar.clean(prices, wl)
    fresh = run_stocks(prices, None, wl, markets=markets)
    if cal is not None:
        fresh["data_cleaning"] = {"tw_holiday_bars": cal}
    if not fresh["stocks"]:
        log.error("no %s stock could be analysed; outputs left untouched", args.market)
        return 2
    # Freshness gate: the market benchmark must have a recent bar (same rule as
    # the full refresh's market gate), else the source is stale and nothing is written.
    bench = wl["benchmarks"][args.market]
    if bench in raw_prices and not args.allow_stale:
        last = raw_prices[bench]["close"].dropna().index[-1]
        age = (pd.Timestamp(now.date()) - last.normalize()).days
        if age > args.max_staleness_days:
            log.error("%s last bar %s is %d days old (> %d): source stale, outputs left untouched",
                      bench, last.date(), age, args.max_staleness_days)
            return 2
    out = Path(args.out) / "stocks.json"
    existing = _read_json(out)
    # No new bar since the last run (e.g. a market holiday): nothing to publish.
    prev_dates = {r["symbol"]: r.get("last_date") for r in (existing or {}).get("stocks", []) if not r.get("stale")}
    if existing and all(prev_dates.get(r["symbol"]) and r["last_date"] <= prev_dates[r["symbol"]] for r in fresh["stocks"]):
        log.info("no new %s bars since the last run; outputs left untouched", args.market)
        return 0
    meta = {"as_of": as_of, "engine_version": __version__, "git_sha": _git_sha()}
    merged = merge_stocks(existing, {**meta, **fresh, "fetch_warnings": warns,
                                     "raw_manifest": {**(existing or {}).get("raw_manifest", {}), **manifest}},
                          markets, wl, as_of)
    _write_json_atomic(out, merged)
    issues: list[dict] = []
    err = _official(args, raw_prices, wl, as_of, cfg, markets)
    if err:
        _issue(issues, "second_source_check", err)
    try:
        ledger.update(Path(args.out), fresh["stocks"], prices, markets, as_of, now, __version__, StockConfig(),
                      all_rows=merged["stocks"])
    except Exception as exc:  # noqa: BLE001
        _issue(issues, "forecast_ledger", exc)
    # Report-only problems of this market run are published with the stock data.
    merged["run_issues"] = {**(merged.get("run_issues") or {}), args.market: {"as_of": as_of, "issues": issues,
                                                                              "raw_archive": _raw_archive(args.market.lower())}}
    _write_json_atomic(out, merged)
    log.info("stocks %s: %d analysed, %d verified, skipped %s", args.market, len(fresh["stocks"]),
             sum(r["backtest"]["verified"] for r in fresh["stocks"]), fresh["skipped"])
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tcd", description="Tech Capex-cycle regime engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("refresh", help="fetch data, run walk-forward, export dashboard JSON")
    r.add_argument("--out", default="../data", help="dashboard data directory")
    r.add_argument("--cache", default=".cache/raw", help="raw download cache")
    r.add_argument("--offline", action="store_true", help="use cached raw files only")
    r.add_argument("--allow-stale", action="store_true", help="skip market freshness gate (backfills/tests)")
    r.add_argument("--allow-intraday", action="store_true",
                   help="publish even while the US session is in progress (unfinished bar)")
    r.add_argument("--max-staleness-days", type=int, default=7)
    r.add_argument("--run-date", help="override run date (YYYY-MM-DD) for freshness checks")
    r.add_argument("-v", "--verbose", action="store_true")
    st = sub.add_parser("stocks", help="refresh one market's stocks only and merge into stocks.json")
    st.add_argument("--market", choices=["TW", "US"], required=True)
    st.add_argument("--out", default="../data")
    st.add_argument("--cache", default=".cache/raw")
    st.add_argument("--offline", action="store_true")
    st.add_argument("--allow-stale", action="store_true", help="skip the benchmark freshness gate")
    st.add_argument("--allow-intraday", action="store_true",
                    help="publish even while the market's session is in progress (unfinished bar)")
    st.add_argument("--max-staleness-days", type=int, default=7)
    st.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # urllib3 logs each request line, query string included, at DEBUG; that
    # would print private API keys (FRED api_key, Twelve Data apikey) under -v.
    logging.getLogger("urllib3.connectionpool").setLevel(logging.INFO)
    try:
        if args.cmd == "stocks":
            return stocks_refresh(args)
        return refresh(args)
    except (FetchError, DataQualityError) as exc:
        log.error("refresh aborted, outputs left untouched: %s", exc)
        return 2
    except Exception:
        log.exception("refresh crashed, outputs left untouched")
        return 1


if __name__ == "__main__":
    sys.exit(main())
