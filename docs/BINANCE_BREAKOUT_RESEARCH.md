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
