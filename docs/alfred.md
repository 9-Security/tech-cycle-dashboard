# ALFRED vintage sensitivity study

[Input panel at 745de22](https://github.com/9-Security/tech-cycle-dashboard/blob/745de221fad8fc8f987007396c009c2a10cb049c/data/panel_monthly.csv) · [Results, refit years and input hashes](alfred-2026-12-19.json)

Using the macro values available at each month-end raised historical Sharpe by 0.129 for v2 and 0.027 for v3 in the covered sample. Both paired 90% intervals include zero. Changes in corporate profits explain the observed portfolio differences. The capital spending comparison covers only two decision months.

## Results

The input snapshot is dated 2026-12-19. The walk-forward test spans January 2000 through November 2026 (323 completed months). Each row uses the original annual refits, lagged execution, cash returns and 15 bp one-way costs. Changed weights count months relative to the matched control.

| Model | Inputs | CAGR | Sharpe | Maximum drawdown | Final NAV | Changed weights |
|---|---|---:|---:|---:|---:|---:|
| v2 | Matched revised values | 2.04% | 0.0800 | −71.90% | 1.7214 | 0 |
| v2 | Historical vintages | 3.83% | 0.2091 | −54.37% | 2.7536 | 35 |
| v2 | Latest available release at decision | 3.61% | 0.1919 | −54.37% | 2.5993 | 40 |
| v3 | Matched revised values | 7.81% | 0.4436 | −56.57% | 7.5703 | 0 |
| v3 | Historical vintages | 8.09% | 0.4711 | −51.14% | 8.1155 | 47 |
| v3 | Latest available release at decision | 8.03% | 0.4670 | −51.14% | 7.9871 | 55 |

A paired moving-block bootstrap of monthly excess returns (12-month blocks, 5,000 draws, seed 0) gives 90% intervals for the Sharpe difference of [−0.021, 0.304] for v2 and [−0.031, 0.125] for v3. These are conditional on the fitted return paths. The bootstrap does not repeat model selection. This historical experiment adds no evidence to the January 2027 holdout.

## What changes

- **Published** replays the six-decimal panel. The script checks every relevant published FRED proxy against an independently rebuilt snapshot score within rounding precision.
- **Matched** uses revised values from the snapshot only for quarters present in the historical vintage. This controls for delayed or missing releases. The matched and published portfolios coincide in this run.
- **Vintage** uses each decision month's ALFRED history for the same quarters. Each trailing window is recomputed using the revisions known on that date. Both matched and vintage retain the 90-day quarter-end lag. The reported revision effect is vintage minus matched.
- **Earnings only** changes corporate profits and holds the investment ratio at matched values. Its performance coincides with the vintage run here.
- **Released** additionally lets the current decision use the newest quarterly observation already available that month. Earlier points in its rolling window keep the 90-day convention. This is a separate timing sensitivity, with Sharpe changes of −0.0172 and −0.0040 relative to vintage.

The engine reselects parameters using only earlier returns in each scenario. Historical revisions changed 26 annual selections for v2 and 8 for v3. This can affect later weights even after SEC signals take over. The JSON also reports the first 160 test months through April 2013, the last return using a proxy signal.

## Coverage limits

ALFRED records vintages by date. The experiment assumes calendar month-end availability and cannot establish intraday tradability. Historical definition changes may contribute to differences alongside routine statistical revisions.

| Series | First archived vintage | Decisions used, including training |
|---|---|---|
| [CP](https://alfred.stlouisfed.org/series/downloaddata?seid=CP) | 1972-07-21 | 235 from December 1992 through June 2012 |
| [GDP](https://alfred.stlouisfed.org/series/downloaddata?seid=GDP) | 1991-12-04 | February and March 2013, paired with IT investment |
| [A679RC1Q027SBEA](https://alfred.stlouisfed.org/series/downloaddata?seid=A679RC1Q027SBEA) | 2013-02-28 | 2 of 244 investment proxy months |

For the 242 earlier investment decisions all scenarios keep the published proxy. Pairing two series from different vintages could distort the ratio. SEC inputs, VIX, market returns and bills are held fixed. The study therefore measures partial macro revision exposure. It cannot establish a fully vintage-correct strategy history.

## Reproduce

Use the engine's locked dependencies and the panel and health files from the same refresh. Running against a later checkout studies its own snapshot.

```sh
cd engine
python -m research.alfred > /tmp/alfred.json
python -m research.alfred --offline > /tmp/alfred-replay.json
cmp /tmp/alfred.json /tmp/alfred-replay.json
```

The command requests dated public ALFRED CSV columns in batches of ten. It caches raw inputs and a URL/hash manifest under `engine/.cache/alfred/<snapshot>/`. Offline mode verifies those hashes. Invalid headers, incomplete quarters, unavailable requested vintages and mismatched baseline signals abort the study. The command writes no dashboard data and runs separately from refresh, PIT checks and promotion.
