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

Only runs that push a data commit are indexed: a full run that writes nothing (e.g. started during the US session) has no build of its own and its snapshot job is skipped (2026-12-28 such a run failed the job instead). The lookup verifies the tagged commit and file hashes. Compare both outputs and inspect the first snapshot for missing rows. Cross-check the Actions deploy job if the index job failed or tags are missing. Git tags can be deleted or moved by privileged users. Restrict updates and deletion of `audit/full/**` with a ruleset while allowing the workflow to create tags. No historical backfill is implied.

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

## Independent monthly audit

The **Monthly execution audit** workflow checks twice daily at 06:45 and
23:45 UTC. Beginning February 2027 it selects the first tagged full deployment
in the following New York calendar month whose completed panel matches the
month being audited. For example, January 2027 uses the earliest February tag
ending in `-panel-2027-01`. A missing tag leaves the audit pending.
The first available tagged deployment is the evidence for the audit. Monitor
the refresh snapshot job for missing tags.

### GitHub setup

1. Open **Settings → Secrets and variables → Actions → Secrets** in the repository.
2. Use **New repository secret** twice. Set `R2_READ_ACCESS_KEY_ID` to the dedicated
   R2 S3 access key ID and `R2_READ_SECRET_ACCESS_KEY` to its S3 secret access key.
   Use Object Read Only scoped to the archive bucket. Keep both separate from
   the writer. Never paste values in workflow inputs or logs.
3. Check the existing `R2_ACCOUNT_ID` secret and the `R2_BUCKET` Actions variable
   (default `tech-cycle-raw`). Keep the upload credentials unchanged.
4. After merge, select **Actions → Monthly execution audit → Run workflow** on
   main. Enable **Verify private ledger download only**. This downloads the
   current private ledger, decompresses it and verifies its SHA-256 on a
   disposable runner. It cannot publish. Leave the box unchecked for monthly
   operation. Renew the reader before expiry.
5. Enable Actions failure notifications. The publisher requires contents write
   access to commit the summary on main, as in the data refresh workflow.

### Evidence and independence

Only the read job's restore step receives the R2 credentials. Full restores
verify the archive identity and each blob. The replay checks the tagged public
raw manifest and private ledger digest, rebuilds the feature panel offline
with the production parsers and feature definitions, and uses the published
annual selections. It independently applies v3's allocation rules and band,
recalculates RV63 from adjusted daily closes, and derives adjusted opening
fills and bill accrual from the archive. It does not refit the strategy or
verify the vendor's own observations. Market corrections that cannot be
reproduced from the archive leave verification incomplete.

For each of the eight portfolios the replay checks every completed month
from January 2027 through the selected panel. It seeds drift from December
2026 and solves for the self-financing trade by bisection. It compares
holdings, costs, monthly net returns, NAV, drawdown, spreads and annual
metrics against the tagged ledger and both trackers. Absolute tolerance
is 1e-9 in each field's native units. The maximum includes shared market
input checks. A shared mismatch can flag all eight rows.

The write job receives only the summary. It appends to
`data/execution_audit.json` on main. The next normal Pages deployment displays
it on Validation. No archive files or private price series are published.
Pass and fail records are preserved. A mismatch fails the audit workflow
after publishing. Restore or replay errors produce an unverified record
and retry on subsequent checks. Inspect the Actions run for infrastructure
errors. This workflow never gates promotion, triggers a refresh, or changes
the separate Codex reconciliation schedule.
