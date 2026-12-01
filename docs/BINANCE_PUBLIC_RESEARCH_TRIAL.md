# Fixed actual historical paper study

This separate, bounded public-data workflow and local CLI are a reproducible
integration experiment, not an investment recommendation or proof of profit.
The fixed BTCUSDT hourly window is December 19–31, 2024 (development,
312 bars), followed by January 1, 2025 (reserved holdout, 24 bars).
The template explicitly uses a simulated 1e-8 BTC lot, 0.01 USDT price tick,
1,000 USDT initial paper cash, fixed fee/slippage assumptions and two
candidate strategies. It does NOT assert these were the exchange's
historical trading filters, actual fee tier, available liquidity or fills.

```sh
python tools/binance_public_research_trial.py --allow-public-download \
  --binary apps/server/target/release/trading-server --output /private/public-study
```

The tool downloads and validates thirteen complete development days first,
creates and emits the exact holdout-plan digest, and evaluates development
walk-forward folds. Only then does it request the one reserved day's
original ZIP and compare that day against the provider's public REST API.
The final scorer requires the original plan digest, exact development prefix,
and frozen next-day boundaries. No secret, order endpoint or live worker is used.
The chronological sequence is locally witnessed; the holdout is old public
data and we cannot certify that nobody had previously viewed it.

The new output contains the template, two pinned manifests, per-day source
receipts, the exact plan file, and an aggregate summary with research hashes,
fold statistics and the one holdout result if eligible. Raw market files and
full candle/transaction reports are temporary, not uploaded as artifacts.
Failures leave partial evidence for investigation, not successful summaries.
The new workflow has no schedule and does not change required offline CI.
It attempts fixed actual-public data and may refuse if source access fails.
No automatically selected strategy is activated. The sample does not
establish ongoing profitability, real-market uptime or authenticated broker
reconciliation. See [holdout research](RUST_PAPER_HOLDOUT.md) and
[historical file evidence](BINANCE_HISTORY_EVIDENCE.md).

The public study workflow now also uses the fixed three-window suite described in [BINANCE_PUBLIC_RESEARCH_SUITE.md](BINANCE_PUBLIC_RESEARCH_SUITE.md). The single-window CLI remains available.
