# Fixed dual-cost paper research

This is the repository-native adaptation of the offline consensus prototype.
It reuses the checked public daily-file exporter and the Rust paper replay;
no broker authentication, production execution, portfolio advice or capital
allocation is part of this experiment.

Fixed BTCUSDT hourly history: development 2025-08-14 through 2025-10-08
UTC, followed by a reserved 2025-10-09 through 2025-10-15 UTC window.
Six fixed candidates (two moving averages, two RSI and two price channels)
are assessed separately under the existing illustrative costs (10/5 bps
fee/slippage) and doubled costs (20/10 bps). These are modeled assumptions
rather than measured historical execution costs.

There are 24 rolling development folds per candidate/profile (48-bar
warmup, 144-bar training and 48-bar test). Every evaluated test starts
with fresh simulated cash. Unselected folds remain null in the report
and contribute zero to the conservative scoring sum. A candidate must
have at least 16 active folds, 13 positive rounded-bps folds, at least
one mean basis point across all 24 fold scores, nonnegative sums in each
six-fold chronological block and no risk halt or sampled drawdown above
the configured 1000-bps limit. All thresholds must pass in both profiles.

If no candidate passes, do not download the reserved period. Otherwise
rank by worst-profile independent-fold sum, then smaller drawdown, then
candidate ID. Freeze both Rust plans; if either final training slice is
ineligible, retain the no-candidate outcome without trying another.
Only then request the reserved data, cross-check the same provider's REST
data, verify the unchanged development prefix and evaluate the frozen
candidate under both costs. A positive holdout with at least two fills
and acceptable drawdown/risk is only a further-research result.

The scores are independent-account sums, not compounded or annualized
returns. Training windows overlap and statistical independence is not
proved. This is a fixed exploratory historical study, not proof of
profitability or approval to trade. The thresholds and candidate grid are
research assumptions. A negative result remains a successful experiment.

```sh
python tools/paper_consensus_research.py --allow-public-download \
  --binary apps/server/target/release/trading-server --output consensus-evidence
```

The output retains the experiment/template, daily checksum receipts,
manifest, all 12 development reports, frozen selection, any selected
holdout plans and final result. The isolated CI workflow runs the same
locked executable on actual public data; the ordinary regression suite
does not access the network. Actual operational and financial validation
remain outstanding.

## Actual first development result and diagnostics

The first public research run
[46780205419](https://github.com/uulab-official/trading/actions/runs/46780205419)
completed the 1,344 hourly bars and 288 candidate/profile/fold slots.
Independent fold-score sums, in basis points (baseline / doubled costs):

| Candidate | Baseline | Doubled |
| --- | ---: | ---: |
| MA 5/20 | -118 | -214 |
| RSI 14 | -43 | -87 |
| MA 12/36 | 35 | -9 |
| RSI 21 | -45 | -56 |
| Channel 20/10 | -96 | -163 |
| Channel 48/24 | -66 | -104 |

No candidate qualified; no reserved data was requested. These are not
cumulative returns, and the modeled cost difference alone does not prove
the cause of losses. The subsequent diagnostics retain each fold's fill
count and modeled fees, common-evaluated versus differently skipped
windows, paired score differences, positive-to-nonpositive transitions
and changed fill counts. Retrospective market context groups the same
development test periods by open-to-close price change (rising >=1%,
falling <=-1%, otherwise range). Those labels use the completed period's
prices and are NOT information known at entry, a live regime classifier
or a trading rule. Regime scores retain skipped-as-zero scoring while
paired differences use only mutually evaluated periods. Neither identical
fill counts nor shared data prove identical execution paths. The new
diagnostics do not alter the fixed candidate grid, selection thresholds,
dates or cost assumptions. Replaying this already observed development
set is not independent confirmation.

## Separate later four-hour exploratory profile

The fixed `--four-hour-followup` profile uses the same six indicator
parameter sets and the same illustrative risk, position and transaction
cost assumptions. It changes the candle horizon, not the production
strategy. Development is 112 UTC days (2025-10-16 through 2026-02-04),
672 four-hour bars, with a reserved 14-day window (2026-02-05 through
2026-02-18, 84 bars). The periods do not overlap the hourly experiment's
development or reserved dates. Its 21 test folds each cover 24 four-hour
bars; 48 warmup and 120 training bars precede each fold. There are three
chronological seven-fold blocks and 252 candidate/profile/fold slots.
The activity minimum is 14/21 and the positive rounded-bps minimum is
11/21, derived from the unchanged two-thirds active and strict-majority
positive criteria. Both cost profiles, nonnegative block sums, mean
score, risk and reserved-period rules remain mandatory. Changing the
horizon and dates together does not establish that the horizon alone
caused a performance difference. The second profile is exploratory,
not independent proof of statistical significance or profitability.

```sh
python tools/paper_consensus_research.py --allow-public-download \
  --four-hour-followup --binary apps/server/target/release/trading-server \
  --output four-hour-evidence
```

The new public-data workflow pins the same Rust executable and runs
this separate fixed profile; it does not change the original hourly
defaults. Both successful and no-candidate research results are retained.

## Observed four-hour result and pretest-context diagnostics

The four-hour public research run
[46790471966](https://github.com/uulab-official/trading/actions/runs/46790471966)
completed 672 bars and 252 candidate/profile/fold slots. No candidate
passed, and the reserved 14 days were not collected.

| Candidate | Baseline fold sum (bp) | Doubled cost fold sum (bp) |
| --- | ---: | ---: |
| MA 5/20 | -89 | -116 |
| RSI 14 | -236 | -257 |
| MA 12/36 | -41 | -53 |
| RSI 21 | -9 | -16 |
| Channel 20/10 | -82 | -97 |
| Channel 48/24 | 0 | 0 |

The last candidate had only one active test fold; a rounded zero
score is not evidence of positive expectancy. The slower horizon
did not establish profitability.

Retrospective test-window labels can explain historical outcomes but
cannot be used as information known at entry. The added pretest
diagnostic classifies the immediately preceding TEST closed bars with
the same fixed +/-1% price-change thresholds. The last context candle
must close strictly before the test starts. Retain a separate prior
context file, its digest, a prior-to-realized regime transition matrix
and both-cost score breakdowns by prior regime. These are descriptive
research results, not a fitted forecasting model or a new trading
filter. They do not modify candidate selection, thresholds or the
reserved periods. Tests mutate a test-period candle and check that
its own prior classification cannot change; the later fold can see
that candle only once it belongs to its preceding window. Actual
arrival latency and future predictive validity remain unverified.

## Matched-date two-market exploratory extension

The fixed later BTCUSDT and ETHUSDT hourly profiles use the same
56-day development interval (2026-02-19 through 2026-04-15 UTC)
and a separate reserved seven-day period (2026-04-16 through
2026-04-22 UTC). The dates follow the earlier four-hour reserved
interval. Both profiles use the original six indicator hypotheses,
24 folds, identical cost profiles and unchanged screening thresholds.
Each market is evaluated independently, with 288 candidate/cost/fold
slots per market. A failed development screen does not fetch its
reserved period; a success freezes only a research candidate.

The simulated account size and risk caps remain unchanged. Fixed
research order quantities differ (0.001 BTC and 0.03 ETH) under the
same artificial tick/lot grid; they are not equal or dynamically
normalized exposures and do not represent a real allocation or
broker quantity recommendation. No portfolio, diversification benefit,
cross-market independence or causal asset effect is established.

All collected data and Rust research reports are bound to the
expected source identity, base/quote units and archive/range digests.
Cross-market or incorrectly scaled reports refuse instead of being
scored. Existing hourly and four-hour profiles remain available.

```sh
python tools/paper_consensus_research.py --allow-public-download \
  --matched-market BTCUSDT --binary apps/server/target/release/trading-server \
  --output matched-btc-evidence
python tools/paper_consensus_research.py --allow-public-download \
  --matched-market ETHUSDT --binary apps/server/target/release/trading-server \
  --output matched-eth-evidence
```

The separate CI matrix runs both fixed historical experiments without
account credentials or production routes. All results, including no
candidate, must be retained. A scoped historical match is not an
authorization to execute orders or proof of profitability.
