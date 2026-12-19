import hashlib
import json

import pytest

from tools.index_deploy import snapshot


def test_first_deployment_is_distinct_from_first_completed_panel(tmp_path):
    health = dict(ok=True, as_of="20270201T010000Z", panel_end="2027-01-31",
                  raw_archive={"index": "runs/42-1-full.json"})
    (tmp_path / "health.json").write_text(json.dumps(health))
    report = dict(as_of=health["as_of"], refresh_run_id="42", execution_ledger={})
    (tmp_path / "validation.json").write_text(json.dumps(report))
    for name in ("series.json", "panel_monthly.csv", "status.json"):
        (tmp_path / name).write_bytes(b"test")
    args = ("42", "1", "a"*40)
    jan, _ = snapshot(tmp_path, "2027-02-01T01:00:00+00:00", *args)
    feb, meta = snapshot(tmp_path, "2027-02-01T06:00:00+00:00", *args)
    assert jan.startswith("audit/full/2027-01/") and feb.startswith("audit/full/2027-02/")
    assert feb.endswith("-panel-2027-01")
    assert meta["sha256"]["series.json"] == hashlib.sha256(b"test").hexdigest()
    assert meta["commit"] == "a"*40 and meta["archive"] == health["raw_archive"]
    assert feb < snapshot(tmp_path, "2027-02-02T01:00:00+00:00", "42", "2", args[-1])[0]
    with pytest.raises(ValueError, match="does not belong"):
        snapshot(tmp_path, "2027-02-01T06:00:00+00:00", "77", "1", args[-1])


def test_first_lookup_survives_redeploy_and_verifies_bytes(tmp_path, monkeypatch):
    import subprocess
    from tools.index_deploy import first

    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                                        *args], text=True).strip()

    git("init", "-q")
    data = tmp_path / "data"
    data.mkdir()
    (data / "health.json").write_text(json.dumps(dict(ok=True, as_of="stamp", panel_end="2027-01-31")))
    (data / "validation.json").write_text(json.dumps(dict(as_of="stamp", refresh_run_id="42")))
    for f in ("panel_monthly.csv", "status.json", "series.json"):
        (data / f).write_bytes(b"original")
    for attempt in ("1", "2"):
        (data / "status.json").write_text(attempt)
        git("add", "data")
        git("commit", "-qm", attempt)
        tag, meta = snapshot(data, f"2027-02-0{attempt}T22:00:00+00:00", "42", attempt, git("rev-parse", "HEAD"))
        git("tag", "-a", tag, "-m", json.dumps(meta))
    assert first("2027-02", "2027-01")["deploy_attempt"] == "1"
    with pytest.raises(ValueError, match="No matching"):
        first("2027-02", "2027-02")
    meta["sha256"]["status.json"] = "0"*64
    git("tag", "-a", "audit/full/2027-02/000", "-m", json.dumps(meta))
    with pytest.raises(ValueError, match="hash mismatch"):
        first("2027-02")
