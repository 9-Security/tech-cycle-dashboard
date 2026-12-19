# Execution realism study

This standalone experiment replays the existing walk-forward v3 and fixed RV63
allocations. It never changes training, the band, selection, promotion, the
published portfolio or the independent January 2027 holdout.

## December 19, 2026 snapshot

January 2000 through November 2026, 323 complete monthly returns. The first
table shows net CAGR with the existing 15 bp one-way cost. The three fill
columns carry drift and rebalance to target monthly.

| Model | Dashboard control | Month-end | Next open | Next close | Next open Sharpe | Next close Sharpe |
|---|---:|---:|---:|---:|---:|---:|
| v3 | 7.81% | 7.81% | 7.65% | 7.31% | 0.4343 | 0.4157 |
| RV63 15% | 8.46% | 8.46% | 8.39% | 8.28% | 0.5164 | 0.5091 |
| RV63 20% | 8.95% | 8.95% | 8.83% | 8.67% | 0.4793 | 0.4695 |
| RV63 25% | 8.97% | 8.97% | 8.85% | 8.67% | 0.4447 | 0.4359 |

Next-open CAGR by drift treatment and **additional** one-way slippage.
Only the monthly policy is shown across all four rates here.

| Model | Reset +0 | On change +0 | Monthly +0 | +5 bp | +10 bp | +25 bp |
|---|---:|---:|---:|---:|---:|---:|
| v3 | 7.64% | 7.58% | 7.65% | 7.59% | 7.53% | 7.36% |
| RV63 15% | 8.38% | 8.39% | 8.39% | 8.35% | 8.31% | 8.20% |
| RV63 20% | 8.84% | 8.83% | 8.83% | 8.80% | 8.78% | 8.69% |
| RV63 25% | 8.85% | 8.85% | 8.85% | 8.83% | 8.81% | 8.75% |

The next-close delay cost v3 about 50 bp of CAGR versus month-end. At next
open v3 traded about 110% of NAV per year versus 68%, 52% and 37% for RV63,
so its slippage sensitivity was higher. RV63 15% had the highest Sharpe at
both delayed fills. These historical comparisons give no prospective ranking.

## Accounting

- Control runs the production additive-cost simulator on the six-decimal
  panel and checks five metrics against validation.json within 0.0001 absolute.
  Compare timing within a policy to isolate delay from cost accounting.
- The first OOS target is already held without an entry charge. No terminal
  liquidation. Thereafter the old position earns returns until the fill.
  Next open and close use the first common trading session after month-end.
  XLK adjusted open equals open times adjusted close divided by close.
  Monthly T-bill growth compounds by elapsed calendar fraction between actual
  closes, assuming 6.5 hours from open to close. Both assets use the panel
  gross factor divided by pre-fill growth for the remaining leg.
- Reset assumes a free restoration to the previous target at each month-end,
  a diagnostic control. Monthly carries actual holdings and restores the
  target at every fill. On change lets holdings drift until the model changes
  its allocation. RV63 repeatedly returns the same target mainly at full
  exposure where there is no cash to cause drift.
- Fees and slippage reduce wealth at the fill. Signed trade x solves
  actual weight + x = target × (1 − rate × |x|). Annual turnover sums
  absolute trades relative to pre-fill wealth per year. Drawdowns use
  monthly endpoints. Sharpe uses monthly T-bill excess returns.
- Daily bars approximate executable prices. This assumes signals are ready
  by the fill, ignores market impact beyond flat slippage and uses adjusted
  prices for reinvestment. It cannot verify actual signal publication times,
  auction liquidity or intramonth drawdowns.

## Reproduce

From engine/ with the locked development dependencies, run
`python -m research.execution > report.json` and then
`python -m research.execution --offline > replay.json`.
Online runs replace the local .cache/execution inputs. Archive that directory
with the matching panel, health and validation files for exact replay.
Offline runs check raw hashes. XLK sessions must agree with the Yahoo NDX
calendar and XLK monthly returns with the panel within 0.000005 absolute.
Provider adjustments can change between downloads.

[All 144 scenarios and input hashes](execution-2026-12-19.json) use the
panel from commit 745de221fad8fc8f987007396c009c2a10cb049c. Each row includes
CAGR, Sharpe, maximum drawdown, final NAV and annual turnover.
