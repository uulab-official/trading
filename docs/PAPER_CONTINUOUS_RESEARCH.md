# Continuous account paper diagnostics

Previous walk-forward results use separate fresh accounts in each test
fold. Their sum is not a cumulative return, and may miss exposure carried
across fold boundaries. This deliberately separate exploratory study
replays the same six candidates from the same historical hourly development
data, on exactly the union of the 24 prior test windows. The earlier
48 warmup bars are used only to initialize indicators. All six simulated
accounts start with the same illustrative cash and operate continuously
for 1,152 test bars; the baseline and doubled modeled fee/slippage
profiles are separate. No candidate is selected and reserved days are not
requested. The dates have already been examined; this is not independent
validation, and comparing with the prior train-filtered fresh-account
folds changes both eligibility and position continuity.

The new Rust command accepts only validated archive-research envelopes,
uses the existing exact paper engine, and caps the continuous input at
2,048 bars and the existing event limit. It does not persist accounts,
contact a broker, or enable execution. The Python wrapper pins the locked
binary, fixed template, manifest and report digests and checks account
arithmetic, fill/fee totals and the chronological marked-equity curve.

Final marked equity includes unrealized positions, not a guaranteed
liquidation price. Realized and unrealized P&L, free cash, remaining lots,
fees and sampled drawdown are reported separately. There is no terminal
liquidation, measured market impact, actual broker reconciliation or
proof of profitability. Results must not be added across candidate
accounts as if they were a portfolio.

```sh
python tools/paper_continuous_research.py --allow-public-download \
  --binary apps/server/target/release/trading-server \
  --output continuous-paper-evidence
```
