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

## First continuous result and independent arithmetic checks

The original continuous public run
[46806586452](https://github.com/uulab-official/trading/actions/runs/46806586452)
completed 1,152 evaluation bars. Rounded marked account returns in bp:

| Candidate | Baseline | Doubled costs |
| --- | ---: | ---: |
| MA 5/20 | -92 | -220 |
| RSI 14 | 11 | -40 |
| MA 12/36 | 9 | -56 |
| RSI 21 | -56 | -65 |
| Channel 20/10 | -117 | -190 |
| Channel 48/24 | -22 | -56 |

No candidate had positive marked returns under both profiles.
This is the earlier exact-head research execution, not the result of the
new audit. The new independent Python reconstruction uses rational
source closes and the fixed tick/lot grid to verify every marked close.
It checks ceiling-rounded fees, cash, held lots, proportional integer
cost basis allocation and realized/unrealized P&L separately.
A fabricated intermediate gain or compensating error between realized
and unrealized P&L must refuse the report even if the final net balance
matches. This audits arithmetic on the reported fills and pinned source
data; it does not independently authenticate real fills, reconstruct
every execution decision, certify intrabar drawdown or establish
liquidation proceeds. No strategy or cost thresholds were changed.

The follow-up source-based audit also checks each simulated attempt's
configured delay, requested buy/held sell quantity, expiry boundary,
and successful fill size against the previous completed candle's volume.
For successful market fills it independently calculates the delayed
opening price with adverse slippage and tick rounding, then matches the
reported fill status. It reports modeled slippage separately from fees.
These are checks against the existing paper assumptions, not measured
liquidity, independent strategy signal replay, independent risk decisions
or real execution. The original six strategies and two cost profiles
remain unchanged.

The previous exact-head arithmetic research run
[46807485416](https://github.com/uulab-official/trading/actions/runs/46807485416)
successfully reconstructed all 13,824 sampled closes (1,152 times six
candidates times two cost profiles), with the same reported P&L.
The new execution audit requires its own verification.

## Fixed-entry paper reference

The optional Rust continuous-research reference emits a single buy
signal at the first evaluated candle close and holds the resulting
position. It uses the same delayed simulated fill, requested quantity,
account cash, market grid, fees, slippage, participation and risk rules
as the candidate accounts. It never retries a rejected/partial entry
and does not liquidate at the end. It is internal to this command,
not a deserializable strategy candidate or a production worker rule.
The ordinary continuous-research command's candidate reports are
unchanged when the option is absent.

The Python comparison now requests this additional separate account
under each cost assumption and applies the same independent accounting
and execution audits to it. It reports exact marked P&L versus zero
return cash and versus the fixed-entry reference, and sampled drawdown
differences. A no-fill or partial-fill reference is explicitly labeled
and does not receive relative-return scores. This is equal initial
cash and requested lot size, NOT equal time in market, exposure or
risk-adjusted alpha. A losing reference can be outperformed by a
losing active strategy, so the report also identifies whether the
candidate beats cash. The benchmark never influences eligibility,
holdout collection or promotion. Past returns remain exploratory;
there is no live execution or terminal liquidation.
