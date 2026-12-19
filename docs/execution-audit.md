# Monthly execution audit

Full refreshes publish `validation.json → execution_ledger` with the same as-of timestamp as the two holdouts. A missing ledger is a report issue. It cannot change signals, select a model or affect promotion. The existing PIT and quality checks still run on their original inputs.

## Reconcile a month

December 2026 seeds drift. Starting January 2027 each completed month adds eight simulated fills across the two trackers. Each snapshot rebuilds the whole series, so preserve the first deployment when investigating subsequent revisions. The market table includes prior RV63, lagged targets, first trading session, gross equity and cash factors before the fill, and full-month returns. The private copy additionally contains raw and adjusted opens and adjusted closes. The Yahoo XLK hash links it to the raw input.

All amounts are in NAV units, with January starting at 1. Positive signed trade means buying XLK. Standard turnover uses prior and current targets at month-end, charging 15 bp additively. Next Open carries the drifted stock and cash balances into the first open, charges 15 bp plus 10 bp slippage on absolute traded value and funds both costs at execution. Reconcile the after-cost stock fraction against the target. Mark each leg to month-end using monthly gross growth divided by its pre-fill factor. The ledger checks monthly returns and final NAV against both trackers. The shared input factors still warrant a separate check against raw bars.

## Find the first successful full deployment

After Pages succeeds a separate job adds an annotated tag to the exact build checkout. Push-only and Taiwan refreshes are excluded. Each tag records deployment time, run, attempt, data SHA, archive pointer, PIT and archive outcomes, and five public file hashes. The deploy month is New York local time and keys sort by UTC. Use a temporary clone with Git and Python 3.11+.

```sh
git fetch origin 'refs/tags/audit/full/*:refs/tags/audit/full/*'
python engine/tools/index_deploy.py --first 2027-02
python engine/tools/index_deploy.py --first 2027-02 --panel 2027-01
```

The lookup verifies the tagged commit and file hashes. Compare both outputs and inspect the first snapshot for missing rows. Cross-check the Actions deploy job if the index job failed or tags are missing. Git tags can be deleted or moved by privileged users. Restrict updates and deletion of `audit/full/**` with a ruleset while allowing the workflow to create tags. No historical backfill is implied.

## Private retrieval

The account owner must create a **Cloudflare R2 Object Read Only** credential scoped to the raw archive bucket. Store it only in the trusted audit runner's secret manager as `R2_READ_ACCESS_KEY_ID` and `R2_READ_SECRET_ACCESS_KEY`. Configure `R2_ACCOUNT_ID` and `R2_BUCKET` there too. Keep the writer credentials confined to the upload workflow. Never paste keys into prompts, logs or repository files. Use a separate, restricted execution environment for private data. Rotate and revoke the reader independently.

Install AWS CLI v2 on the audit runner. The restore command now requires the reader pair for both modes and no longer accepts writer credentials as a fallback. It only calls GetObject. R2 enforces the actual permission scope. A bucket reader can access other objects in that bucket. Use a dedicated bucket or scoped broker if that access is excessive.

From a trusted checkout with fetched tags, use the verified commit printed above and a fresh private destination outside the repo.

```sh
work=$(mktemp -d)
git show "${COMMIT}:data/validation.json" > "$work/validation.json"
python engine/tools/restore_raw.py --validation "$work/validation.json" --out "$work/ledger"
# For independent price verification use the exact archive key in the tag.
python engine/tools/restore_raw.py --index "$ARCHIVE_INDEX" --out "$work/raw"
```

Ledger-only mode retrieves one blob by its published SHA-256. Full restore verifies index identity and per-file hashes. Compare restored XLK bytes with the published XLK hash before relying on prices. Check archive success separately because the public digest is calculated before upload. Treat a missing archive, partial restore or missing credentials as unverified. Never publish restored files.
