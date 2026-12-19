"""Rebuild a raw cache directory from an R2 archive index (see archive_raw.py).

    python tools/restore_raw.py --index runs/123-1-full.json --out /tmp/raw
    python -m tcd refresh --offline --allow-stale --cache /tmp/raw --out /tmp/out

Every file is checked against its SHA-256 before it is written. Requires a dedicated
bucket-scoped Object Read Only key pair in R2_READ_* and AWS CLI.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REQUIRED = ("R2_ACCOUNT_ID", "R2_READ_ACCESS_KEY_ID", "R2_READ_SECRET_ACCESS_KEY", "R2_BUCKET")


def get(bucket: str, key: str, dest: Path, env: dict) -> None:
    endpoint = f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
    r = subprocess.run(["aws", "s3api", "get-object", "--bucket", bucket, "--key", key,
                        str(dest), "--endpoint-url", endpoint], env=env, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"get-object {key} failed (exit {r.returncode})")


def main() -> int:
    ap = argparse.ArgumentParser()
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--validation", type=Path, help="restore only the private ledger pinned by validation.json")
    source.add_argument("--index", help="runs/<run_id>-<attempt>-<scope>.json (health.json -> raw_archive.index)")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    missing = [k for k in REQUIRED if not os.environ.get(k)]
    if missing:
        print(f"missing settings: {', '.join(missing)}", file=sys.stderr)
        return 2
    bucket, out = os.environ["R2_BUCKET"], Path(args.out)
    if not re.fullmatch(r"[0-9a-f]{32}", os.environ["R2_ACCOUNT_ID"]):
        raise RuntimeError("invalid R2 account")
    if args.index and not re.fullmatch(r"runs/([0-9]+)-([0-9]+)-(full|tw)\.json", args.index):
        raise RuntimeError("invalid archive key")
    if os.environ["R2_READ_ACCESS_KEY_ID"] == os.environ.get("R2_ACCESS_KEY_ID"):
        raise RuntimeError("use a separate read-only credential")
    env = dict(PATH=os.environ["PATH"], AWS_ACCESS_KEY_ID=os.environ["R2_READ_ACCESS_KEY_ID"],
               AWS_SECRET_ACCESS_KEY=os.environ["R2_READ_SECRET_ACCESS_KEY"], AWS_DEFAULT_REGION="auto",
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true", AWS_PAGER="", AWS_RESPONSE_CHECKSUM_VALIDATION="when_required")
    if out.exists() or out.is_symlink():
        raise RuntimeError("restore destination must be new")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp:
        if args.validation:
            report = json.loads(args.validation.read_bytes())
            digest = (report.get("execution_ledger") or {}).get("private_sha256")
            if not digest:
                raise RuntimeError("no pinned execution ledger")
            index = {"files": {"execution_ledger.json": {"sha256": digest}}}
        else:
            ip = Path(tmp) / "index.json"
            get(bucket, args.index, ip, env)
            index = json.loads(ip.read_text())
            expected = f"runs/{index['run_id']}-{index['attempt']}-{index['scope']}.json"
            if expected != args.index or not index["files"]:
                raise RuntimeError("incorrect or empty archive index")
        for rel, meta in index["files"].items():
            if (not rel or Path(rel).is_absolute() or ".." in Path(rel).parts
                    or str(Path(rel)) != rel or rel == "." or "\\" in rel
                    or not re.fullmatch("[a-f0-9]{64}", meta["sha256"])):
                raise RuntimeError("unsafe archive entry")
        out.mkdir(mode=0o700, parents=True)
        for rel, meta in index["files"].items():
            gz = Path(tmp) / "blob.gz"
            get(bucket, f"blobs/{meta['sha256']}.gz", gz, env)
            size = 32 * 1024**2 if args.validation else meta["bytes"]
            if not 0 <= size <= 512 * 1024**2:
                raise RuntimeError("invalid archive file size")
            with gzip.open(gz) as stream:
                data = stream.read(size + 1)
            if hashlib.sha256(data).hexdigest() != meta["sha256"] or len(data) > size or (args.index and len(data) != size):
                raise RuntimeError(f"hash mismatch for {rel}")
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    print(f"restored {len(index['files'])} files to {out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as exc:
        print(f"restore failed: {exc}", file=sys.stderr)
        sys.exit(1)
