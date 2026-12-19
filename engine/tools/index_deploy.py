"""Index successful full deployments with append-only, sortable annotated Git tags."""
import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


def snapshot(data, deployed, run, attempt, commit):
    health = json.loads((data / "health.json").read_bytes())
    report = json.loads((data / "validation.json").read_bytes())
    if (not health["ok"] or report["as_of"] != health["as_of"]
            or report.get("refresh_run_id") != run):
        raise ValueError("Build does not belong to this full refresh")
    utc = datetime.fromisoformat(deployed).astimezone(timezone.utc)
    local = utc.astimezone(ZoneInfo("America/New_York"))
    panel = datetime.fromisoformat(health["panel_end"]).strftime("%Y-%m")
    files = ("health.json", "validation.json", "status.json", "series.json", "panel_monthly.csv")
    hashes = {f: hashlib.sha256((data / f).read_bytes()).hexdigest() for f in files}
    meta = dict(run=run, deploy_attempt=attempt, deployed_at=deployed, commit=commit,
                as_of=health["as_of"], panel_end=health["panel_end"], sha256=hashes,
                archive=health.get("raw_archive"), ledger_available=report.get("execution_ledger") is not None)
    # Independent keys avoid races and preserve the original across re-runs.
    tag = f"audit/full/{local:%Y-%m}/{utc:%Y%m%dT%H%M%S}Z-{run}-{attempt}-panel-{panel}"
    return tag, meta


def first(month, panel=None):
    """Look up the earliest local tag and check its commit and published bytes."""
    datetime.strptime(month, "%Y-%m")
    pattern = f"audit/full/{month}/*"
    if panel:
        datetime.strptime(panel, "%Y-%m")
        pattern += "-panel-" + panel
    tags = subprocess.check_output(["git", "tag", "--sort=refname", "-l", pattern], text=True)
    if not tags:
        raise ValueError("No matching local deployment tags")
    tag = tags.splitlines()[0]
    ref = "refs/tags/" + tag
    meta = json.loads(subprocess.check_output(["git", "tag", "-l", tag, "--format=%(contents)"]))
    commit = subprocess.check_output(["git", "rev-parse", ref + "^{commit}"], text=True).strip()
    if meta["commit"] != commit:
        raise ValueError("Deployment commit mismatch")
    for name, digest in meta["sha256"].items():
        data = subprocess.check_output(["git", "show", f"{commit}:data/{name}"])
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Deployment hash mismatch")
    return dict(meta, tag=tag)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="CI only, index a successful deployment")
    mode.add_argument("--first", help="New York deployment month YYYY-MM")
    parser.add_argument("--panel", help="optional completed panel YYYY-MM")
    args = parser.parse_args()
    if args.first:
        print(json.dumps(first(args.first, args.panel), indent=2))
        return
    if args.panel:
        parser.error("--panel requires --first")
    env = os.environ
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    tag, meta = snapshot(Path("data"), env["DEPLOYED"], env["GITHUB_RUN_ID"],
                         env["DEPLOY_ATTEMPT"], commit)
    meta["archive_step"] = env["ARCHIVE_STATUS"]
    meta["pit_step"] = env["PIT_STATUS"]
    ref = "refs/tags/" + tag
    remote = f"https://github.com/{env['GITHUB_REPOSITORY']}.git"
    if subprocess.check_output(["git", "ls-remote", remote, ref]):
        print("Already indexed", tag)
        return
    subprocess.run(["git", "-c", "user.name=github-actions[bot]", "-c",
                    "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "tag", "-a", tag, "-m", json.dumps(meta, sort_keys=True), commit], check=True)
    subprocess.run(["git", "push", remote, ref], check=True)


if __name__ == "__main__":
    main()
