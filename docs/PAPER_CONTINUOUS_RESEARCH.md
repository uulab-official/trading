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

## Continuous-path and cost diagnostics

The report now reconstructs final cash and held lots from the ordered,
exact simulated fills, with separate buy/sell notional, paid fees and
gross turnover relative to initial paper cash. A mismatch, impossible
negative cash/holdings, fill on or before its signal, or a fill without
price/quantity evidence refuses the result. This is a consistency check
on the simulated account, not independent broker reconciliation.

The marked equity path retains four equal 288-bar chronological blocks
without resetting positions or capital, close-only drawdown, the longest
and current consecutive closes below the prior peak, closes below
initial cash, and positive/negative/flat changes. Block P&L amounts must
sum to the final marked P&L. Close-only drawdown cannot exceed the
engine's broader sampled open/fill/close maximum. These are sampled
observations, not an intrabar risk bound. Fee addback is a descriptive
accounting quantity, not a simulated zero-fee counterfactual.

Both modeled cost profiles are compared per candidate on identical
data. Report marked-equity and fee differences and whether both profiles
have positive marked P&L. Different execution paths remain possible;
this is neither a causal decomposition nor a selection rule. There is
still no automatic promotion, live orders, terminal liquidation or
proof of prospective profitability.
