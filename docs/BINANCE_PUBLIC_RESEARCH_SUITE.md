# Fixed three-window public historical paper study

This extends the original single-window experiment without changing
strategy parameters, capital, risk policy, market unit assumptions,
fees, slippage or selection method. The example review criteria remain
illustrative and were written after the first study. No actual order or
strategy promotion is part of the research workflow.

The three fixed adjacent, nonoverlapping UTC windows are:

| Development (13 days) | Reserved holdout |
|---|---|
| 2024-12-19 to 2024-12-31 | 2025-01-01 |
| 2025-01-02 to 2025-01-14 | 2025-01-15 |
| 2025-01-16 to 2025-01-28 | 2025-01-29 |

Each has 312 development and 24 holdout hourly candles; total 1,008
historical BTCUSDT candles. The first window's result was previously known.
The next two windows were selected as its chronological successors, not
by examining their profits. Nonoverlap does not imply statistical
independence or untouched data; all are old public prices from one venue.

The suite publishes a fixed plan with the exact dates, strategy template
digest, policy, selection settings and executable digest **before**
requesting any data. Every window runs the existing checksum-verified
historical study, pins its holdout plan before requesting the reserved day,
and compares the complete holdout day against public REST. It checks the
retained summary and original assumptions, scores all windows (even when
the first is negative), and passes every summary to the existing review
gate. A blocked result is valid evidence, not a reason to tune or retry
with different settings. Failed data access, malformed evidence, changed
binary or policy stops without publishing a completed suite summary.

```sh
python tools/binance_public_research_suite.py --allow-public-download \
  --binary apps/server/target/release/trading-server \
  --output /private/research-suite \
  --policy /private/policy.json --expected-policy-sha256 TRUSTED_POLICY_DIGEST
```

The existing public history study workflow now runs the three-window
suite with the repository example policy, preserving receipts, plan
digests and derived aggregate reports; raw market data stays temporary.
CI-computed policy/summary hashes provide consistency, not independent
trust anchors. Actual profitability, historical trading filters, broker
permissions, real fill costs, and continuous operation remain unproven.
Even if all thresholds pass, operational_approval and safe_to_submit
remain false. No new strategy is selected for actual trading.

The research workflow uses a locked release build, reports the binary byte size,
and emits identifier-shaped refusal codes for bounded diagnostics. The binary
size ceiling stays at 128 MiB; no relaxed validation or strategy change.

The extended profile and current public study workflow are documented in [BINANCE_EXTENDED_HOLDOUT.md](BINANCE_EXTENDED_HOLDOUT.md).
