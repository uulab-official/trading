# Extended holdout study (fixed later historical periods)

The original three-window study completed using 1,008 actual public BTCUSDT
hourly bars ([run 46566460255](https://github.com/uulab-official/trading/actions/runs/46566460255)).
All three one-day reserved holdouts had no fills. To test the unchanged
candidate assumptions over a longer test interval, the extended profile
uses three subsequent, nonoverlapping 28-day periods:

| Development (21 days) | Reserved holdout (7 days) |
|---|---|
| 2025-01-30–2025-02-19 | 2025-02-20–2025-02-26 |
| 2025-02-27–2025-03-19 | 2025-03-20–2025-03-26 |
| 2025-03-27–2025-04-16 | 2025-04-17–2025-04-23 |

This is 2,016 hourly bars, 168 reserved bars per study. The longer periods
were selected chronologically after the prior study, not on performance.
The original strategy, capital, modeled costs, risk, 120-bar training,
24-bar walk-forward test windows and example review policy stay unchanged.
The final holdout uses a single frozen candidate, the same original
24-bar indicator warmup, fresh simulated capital and 168 evaluation bars
(within the 240-bar replay limit). Each reserved daily ZIP is requested
only after the plan has been frozen and is checked against public REST.
The research review now checks overlaps across the *entire* reserved
period, including multi-day holdouts, and blocks mixed window durations.

Run the existing suite with `--extended-holdout`. The original profile
remains the default local command; the bounded public study CI exercises
the extended profile. The plan, manifest digests, binary digest, receipts
and final aggregate results are retained; raw historical files remain
temporary. These dates are old public information, not an untouched
future observation. No statistical independence, real-market profitability,
historical filters or actual execution quality is established. A negative
result is valid research, not a reason to relax criteria or promote a
different strategy. No real money or broker order is used.
