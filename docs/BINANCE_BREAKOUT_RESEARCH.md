# Exploratory channel-breakout paper research

The new candidate uses the close of a completed candle and the highs/lows
of strictly previous candles. Entry requires close above the highest
high of the last 20 bars; exit requires close below the lowest low of
the last 10 bars. Equality is not a signal. It has no short position,
leveraged trade or special execution path: the existing paper replay
enforces delayed execution, simulated costs, liquidity and risk gates.
Its configuration is accepted only in the offline replay specification;
existing live worker strategy registration and baseline templates are not changed.

The exploratory study appends the fixed 20/10 candidate to MA 5/20 and RSI 14.
It does not tune parameters from the known earlier results. The original
cash, costs, lot assumptions, risk settings and selection procedure remain
unchanged. Development: 2025-04-24 through 2025-05-14 UTC. Reserved holdout:
2025-05-15 through 2025-05-21 UTC. This is the next chronological 28-day
period after the earlier three extended studies, not an untouched future sample.
The plan, executable and candidate template are pinned; a 120-bar training
selection is frozen before downloading the seven reserved days, which are
cross-checked against public REST. Every candidate's training result is retained,
but only the selected candidate is tested on the reserved window. No
reselections or automatic promotion. A single window cannot meet the existing
three-study policy, even if profitable. The result is exploratory evidence,
not approval or investment advice. Run only with an isolated new output path.

```sh
python tools/binance_breakout_research.py --allow-public-download \
  --binary apps/server/target/release/trading-server --output /private/channel-study \
  --policy apps/server/config/paper_research_review_example.json \
  --expected-policy-sha256 TRUSTED_POLICY_DIGEST
```

The public workflow uses no broker credentials. Unit and replay regressions
test prior-channel boundaries, equality, warmup and delayed simulated fills.
This does not verify actual execution costs, out-of-sample profitability,
actual account operation or a live strategy.

## First actual exploratory result

[Public research run 46611217014](https://github.com/uulab-official/trading/actions/runs/46611217014)
completed on the original exploratory revision. All three candidates met
the existing training fill/drawdown eligibility screen. Their final
120-bar development results were MA -20 bps (10 fills), RSI +19 bps
(3 fills), and channel -22 bps (4 fills). The frozen selection was RSI,
not the channel candidate. The selected RSI holdout had +47 bps and
four simulated fills. Only 3 of 15 rolling development test folds were
positive, with a mean test return of zero bps. The research decision
remains BLOCKED. No reserved-period performance is claimed for the
unselected channel or MA candidate. These are historical simulated
results, not actual broker fills, and this one exploratory study is
not independent confirmation or permission to deploy.

## Three-window chronological follow-up

The original 28-day trial remains available unchanged. The optional
`--three-window-followup` profile fixes three later, nonoverlapping
28-day intervals, using the same three strategy definitions, cost and
risk assumptions, training and rolling evaluation rules, and review policy.

| Development (UTC) | Reserved holdout (UTC) |
|---|---|
| 2025-05-22 to 2025-06-11 | 2025-06-12 to 2025-06-18 |
| 2025-06-19 to 2025-07-09 | 2025-07-10 to 2025-07-16 |
| 2025-07-17 to 2025-08-06 | 2025-08-07 to 2025-08-13 |

This is 2,016 additional hourly bars. Pin the full date schedule, binary,
template and review policy before downloading the first day. Every window
freezes its development-selected candidate before accessing reserved data.
All windows must complete, including negative findings; each retained
result and summary is checked against the requested identity and policy.
An incomplete or inconsistent study must not publish a full suite result.
The common review gate checks consistency of the frozen candidate,
minimum study count, return, drawdown and fill thresholds. It does not
relax those thresholds if a strategy fails. This fixed follow-up uses
historical public data, not a prospectively unseen live sample, and
nonoverlap does not establish statistical independence. The new profile
does not change the strategy or approve trading.
