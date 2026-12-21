"""Select a pinned deployment and emit a small allowlisted Actions output."""
import argparse
import json
import os
from datetime import datetime
from pathlib import Path
import re
import subprocess
from zoneinfo import ZoneInfo

from tools.index_deploy import first


def emit(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for k, v in values.items():
            if "\n" in v or "\r" in v:
                raise ValueError("Invalid job output")
            print(f"{k}={v}", file=stream)


def due(today, history):
    year, month = today.year, today.month
    while (year, month) > (2027, 1):
        deployment = f"{year:04}-{month:02}"
        year, month = (year-1, 12) if month == 1 else (year, month-1)
        panel = f"{year:04}-{month:02}"
        if history.get(panel, {}).get("status") not in ("pass", "fail"):
            yield deployment, panel


def select(work, smoke):
    if smoke:
        emit(mode="smoke")
        return
    history = json.loads(Path("../data/execution_audit.json").read_text())["months"]
    for deployment, panel in due(datetime.now(ZoneInfo("America/New_York")), history):
        pattern = f"audit/full/{deployment}/*-panel-{panel}"
        if not subprocess.check_output(["git", "tag", "-l", pattern]):
            continue
        meta = first(deployment, panel)
        commit = meta["commit"]
        if not re.fullmatch("[a-f0-9]{40}", commit) or not re.fullmatch("[0-9]+", meta["run"]):
            raise ValueError("Invalid snapshot")
        for f in ("validation.json", "health.json"):
            (work/f).write_bytes(subprocess.check_output(["git", "show", f"{commit}:data/{f}"]))
        report = json.loads((work/"validation.json").read_bytes())
        health = json.loads((work/"health.json").read_bytes())
        key = (health.get("raw_archive") or {}).get("index", "")
        if (report["refresh_run_id"] != meta["run"] or health["panel_end"][:7] != panel
                or health["as_of"] != report["as_of"]):
            raise ValueError("Archive identity mismatch")
        (work/"receipt.json").write_text(json.dumps(dict(month=panel, commit=commit, run=meta["run"],
            validation_sha256=meta["sha256"]["validation.json"], audit_run=os.environ["GITHUB_RUN_ID"])))
        valid = re.fullmatch(r"runs/" + meta["run"] + r"-[0-9]+-full\.json", key)
        emit(mode="monthly", index=key if valid else "")
        return
    print("No new completed holdout snapshot yet.")


def audit(work):
    summary = json.loads((work/"receipt.json").read_bytes())
    phase = "restore"
    try:
        if os.environ.get("RESTORED") != "success":
            raise ValueError("Restore failed")
        phase = "replay"
        from .replay import replay
        rows = replay(work/"raw", json.loads((work/"health.json").read_bytes()),
                      json.loads((work/"validation.json").read_bytes()), summary["month"])
        summary.update(status="pass" if all(r["passed"] for r in rows) else "fail", rows=rows)
    except Exception:
        # Never publish private input, vendor errors, credentials or tracebacks.
        summary.update(status="unverified", phase=phase, rows=[])
    emit(summary=json.dumps(summary, allow_nan=False), status=summary["status"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=["select", "audit"])
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    work = Path(os.environ["RUNNER_TEMP"])
    if args.step == "select":
        select(work, args.smoke)
    else:
        audit(work)
