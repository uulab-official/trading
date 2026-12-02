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

## Recorded result and diagnostic review

The actual extended study [run 46570926974](https://github.com/uulab-official/trading/actions/runs/46570926974)
returned a blocked research decision. All three frozen candidates were RSI-14.

| Holdout start (UTC) | Positive development folds | Mean test return (bps) | Holdout fills | Holdout return (bps) | Holdout sampled MDD (bps) |
|---|---:|---:|---:|---:|---:|
| 2025-02-20 | 5/15 | -2 | 3 | -110 | 125 |
| 2025-03-20 | 2/15 | -4 | 4 | 13 | 4 |
| 2025-04-17 | 4/15 | 0 | 4 | 24 | 3 |

Only 11 of 45 evaluated development folds had positive returns. The
reserved windows have 11 simulated fills in total; each starts with
fresh simulated capital, so their results are not a compounded portfolio
return. The positive-fold ratio and mean test return fail the unchanged
review policy in all three windows. No strategy is promoted.

The research review now exposes validated per-window return, fee atoms,
drawdown, fill and fold counts plus descriptive aggregate counts and
return ranges. Missing holdout candidates remain missing, not zero-return
observations. Fresh-cash zero-fill holdouts with nonzero fees, return or
drawdown are refused as inconsistent. These diagnostics do not modify the
strategy, execution settings, thresholds or decision criteria, and cannot
establish statistical independence, real execution costs or profitability.

## Reserved-window market context

The study now records the raw price change from the first reserved bar's
open to the final reserved bar's close, and sampled price drawdown from
that opening price and subsequent closes. Calculations use exact rational
arithmetic; displayed basis points are truncated toward zero. A fixed
descriptive label is rising at +1% or more, falling at -1% or less,
and range otherwise. Cash is shown as a zero-return reference.

The market context is computed only after the reserved plan has been
evaluated, using the same validated historical bars. It does not select
a candidate, alter the thresholds or establish an executable buy-and-hold
benchmark. It omits fees, slippage, lot constraints and comparable capital
exposure. Do not subtract it from the simulated strategy return and call
the difference risk-adjusted alpha. Older summaries without market context
remain usable but the suite does not invent missing reference prices.

## Fixed transaction-cost stress study

The optional `--cost-stress` profile doubles the illustrative per-fill
fee from 10 to 20 basis points and slippage from 5 to 10 basis points.
All other template settings, historical windows, development selection
method and review policy remain unchanged. Both profiles pin their own
template before public data collection and independently freeze their
candidate before downloading the reserved period. The stress candidate
may differ because development costs differ; this is a complete
pipeline sensitivity check, not a fixed-trade fee subtraction or a
causal estimate of one strategy's cost sensitivity.

The public history CI runs both profiles, checks matching development and
full historical manifest digests, and retains both negative or positive
research findings. It does not choose whichever result is higher, lower
the review threshold, or promote a strategy. Reusing known historical
windows does not create additional independent out-of-sample evidence.
The stress assumptions are hypothetical, not current exchange fees or
a recommendation to trade.


## Matched cost comparison (offline)

Compare the two retained `suite-summary.json` files using their independently
retained SHA-256 digests:

```sh
python tools/paper_cost_comparison.py \
  --baseline /path/to/baseline/suite-summary.json \
  --expected-baseline-sha256 "$BASELINE_SHA256" \
  --stress /path/to/stress/suite-summary.json \
  --expected-stress-sha256 "$STRESS_SHA256"
```

Keep both original output directories, including each `suite-plan.json` and
`window-1/summary.json` through `window-3/summary.json`. The CLI verifies
these retained files against the digest-pinned suite summary by default.
It independently reconstructs the complete research review (including the
global refusal reasons and unique plan checks), and also compares each
retained window with its receipt and the fixed suite plan. Missing or
changed files are refused. Use `--summary-only` only for older exports
without the original directories; the report explicitly labels this
weaker diagnostic as not having verified the retained files.

The comparison requires matching historical window dates, durations, public-data
manifest digests, engine binary and review policy. The stress fee and slippage
must be exactly twice their baseline counterparts. Each window's published
review findings and descriptive totals are independently recomputed from the
retained summary receipts. No public download, credential or order is required.

The output separates both selected candidates, modeled fees, fills, drawdown,
net return and threshold failures. The return difference is a **pipeline
difference**, not an estimate of the causal effect of transaction costs on
identical trades: independently selected candidates and fill paths can differ.
Missing holdouts stay missing rather than being scored as flat returns.

Exit codes: 0 = diagnostic only, eligible for further independent review;
2 = completed comparison, blocked; 3 = invalid or inconsistent evidence.
Both profiles must pass their existing research review, retain the same
candidate in every matched window and show active, positive stress holdouts.
No outcome authorizes live orders or automatic strategy promotion. File hashes
pin the suite, its plan and window-summary bytes, not authenticated source
data or historical trading rules. Raw candles, individual executions and
underlying market-data manifests are not re-audited by this command; they
still require independent review.

The matching and refusal regressions are included in
`apps/server/tests/test_binance_public_research_suite.py` and therefore the
existing `python tools/offline_checks.py` discovery list. No new network
permission is introduced.


## One-command paired research run

Instead of manually running the baseline and doubled-cost suites and then
comparing them, run both through the paired research entrypoint. Use the
existing independently retained review-policy SHA-256 and a built research
binary. The output directory must be new, and its parent must exist.

```sh
python tools/paper_cost_pair.py \
  --allow-public-download \
  --binary apps/server/target/release/trading-server \
  --output data/paired-study-001 \
  --policy apps/server/config/paper_research_review_example.json \
  --expected-policy-sha256 "$POLICY_SHA256" \
  --extended-holdout
```

The pair plan fixes both cost profiles, dates, policy and engine digest
before any historical download. The existing bounded public research suite
runs independently for each profile; its saved plan and window summaries
are verified again after both profiles finish. The final comparison also
requires matching historical-data manifest digests. Downloads are repeated
by each profile, and neither a matching manifest nor a digest proves an
authenticated broker execution.

The new output tree contains `pair-plan.json`, `baseline/`, `stress/`
and, only after a complete consistent comparison, `pair-summary.json`.
Preserve the plan digest emitted before execution and the output tree.
A partial or interrupted run is never overwritten; use a fresh directory
for a deliberate rerun. A blocked baseline does not skip the stress study.

Exit status 0 is diagnostic-only further review, 2 is a valid completed
but blocked comparison, 3 is refused/incomplete evidence, and 130 is
operator interruption. No status enables actual orders, automatic
promotion, or real-money allocation. The fixture regressions exercise
completion, interrupted second-profile preservation, post-baseline
tampering, and preflight refusal without public requests.


## Re-audit and view a completed paired study

Retain both the original paired plan SHA-256 (emitted before the study) and
the completed paired summary SHA-256 independently of the study directory.
A private static Korean research dashboard can then be generated offline:

```sh
python tools/paper_pair_report.py \
  --directory data/paired-study-001 \
  --expected-plan-sha256 "$PAIR_PLAN_SHA256" \
  --expected-summary-sha256 "$PAIR_SUMMARY_SHA256" \
  --output data/paired-study-001-review.html
```

The reader rechecks both retained suites and their plans and window
summaries against the externally pinned pair plan and summary, independently
recomputes the cost comparison, and refuses a contradictory result. Existing
output files are never overwritten. The HTML displays separate period returns,
sampled drawdown, fills, candidates, cost assumptions and refusal reasons.
It does not sum the independent-period returns or imply current balances.
Exit 2 is a completed, blocked study with a report; exit 0 is further
review only; exit 3 refuses inconsistent evidence or output errors.
No network calls, scripts, orders or automatic promotion are involved.
This is a summary/plan audit, not a new economic replay of raw market data,
authenticated source validation, or real-time operator dashboard.
