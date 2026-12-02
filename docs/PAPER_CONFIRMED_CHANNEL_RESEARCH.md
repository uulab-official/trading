# Fixed confirmed-channel PAPER research

The earlier indicator research did not establish stable net returns.
This is a separate, predeclared exploratory comparison of an existing
price-channel hypothesis with a version that additionally checks the
completed signal candle's volume relative to the preceding entry
window and bounds its price range. The entry conditions are research
assumptions, not recommended trading parameters.

Both candidates use a 20-bar entry channel and 10-bar exit channel.
The confirmation variant requires signal volume at least 120% of the
preceding 20-bar mean, a nonzero preceding mean and a signal high-low
range no greater than 2% of its close. The channel and volume mean
exclude the current candle. Exits do not depend on the entry filters.
The implementation uses exact integer comparisons on the normalized
paper price and volume units; invalid inputs do not emit a buy signal.
Existing simulated delayed fills and risk rules remain unchanged.
The variant is registered only in the paper replay engine, not in
the production strategy worker registry.

Development: BTCUSDT hourly public data from 2026-04-23 through
2026-06-17 UTC (56 days, 1,344 bars). A separate seven-day window
2026-06-18 through 2026-06-24 is reserved and requested only if a
candidate passes the unchanged consensus screen and both plans are
frozen. The period follows the earlier matched-market study. There
are 24 rolling test folds per candidate/cost profile and 96 total
candidate/profile/fold slots. The existing illustrative cost and risk
assumptions are unchanged. The criteria remain the same even if the
new filter reduces activity; a sparse or losing strategy is not
promoted. The two fixed hypotheses are not a search over thresholds.

```sh
python tools/paper_consensus_research.py --allow-public-download \
  --confirmed-channel-study --binary apps/server/target/release/trading-server \
  --output confirmed-channel-evidence
```

The dedicated workflow runs the Rust tests, the locked executable
and the actual public data study. Synthetic regressions cover strict
breakout and volume boundaries, entry-range rejection, exit independence,
warmup, malformed parameters, and delayed execution and future data
isolation. Historical results are exploratory and do not establish
prospective profitability or actual market impact. No real account
access, capital allocation, execution authorization or automatic
strategy promotion is provided.

## First observed result and integration

The initial actual-data run
[46811674891](https://github.com/uulab-official/trading/actions/runs/46811674891)
returned independent fold-score sums of +22/+4 bp for the control
and +23/+7 bp for confirmation (baseline/doubled costs). The modeled
fill counts were 17 versus 15 under both profiles. Both candidates
failed the unchanged activity, positive-fold, mean and chronological
block criteria; no reserved data was collected. Neither is eligible.

The integrated workflow preserves the exact public data, then repeats
the study offline with the same trusted binary and compares the complete
bundle. The added comparison distinguishes mutually evaluated windows
from skipped windows and reports paired score changes, fills and fees
separately from the all-window skipped-as-zero score. It is descriptive,
not a causal decomposition, cumulative return or selection input.
