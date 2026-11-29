# Long-history archive research (offline only)

The existing 240-bar replay and 2,048-bar forward-account limits are unchanged.
The new archive research path accepts up to 8,192 contiguous closed bars and
256 complete nonoverlapping test folds. Each training or test replay, including
prior warmup, remains bounded to 240 bars. No accounts are created or advanced.

From a previously audited archive, retain the independently verified head.
Export an explicit historical range (never silently select a sliding range):

```sh
python tools/binance_public_archive.py research-export data/binance-history/btc.sqlite \
  --start-open-ms FIRST_BAR_UTC_MS --count 4000 --template data/btc-paper-template.json \
  --expected-head TRUSTED_ARCHIVE_HEAD > data/research-input.json
apps/server/target/release/trading-server paper-walk-forward \
  --archive-input --input data/research-input.json --train-bars 160 --test-bars 40 \
  --min-train-fills 2 --max-train-drawdown-bps 1000 > data/research-report.json
```

The numbers above are research examples, not recommended trading parameters.
Use a compatible immutable template with valid historical market rules, explicit
risk, costs and warmup (warmup plus each window must be <=240). The Python
export checks the full archive hash, exact retained head, range alignment,
identity and count in one read transaction. Historical research may use a
stopped or old archive: it is not a current market health assertion. The report
binds the complete input, declared source identity, archive and range-end hash,
and research settings. Rust validates the supplied evidence format, not an
authenticated exchange or independent proof of archive origin.

Candidate selection uses training only, with the existing deterministic
eligibility and tie-break policy. Each selected test starts with fresh capital,
prior indicator warmup, no training holdings or delayed orders. Skipped folds
have no fabricated return. All input, even an unscored tail, is validated.
The larger input is not cloned into each fold; only bounded windows replay.

Results include per-fold selection, test P&L/fees/drawdown, mean/median/worst
test returns, negative/flat/positive counts and selection counts. The test
window's underlying price direction and change are descriptive hindsight
labels, NOT selection signals, executable buy-and-hold returns or predictors.
No compounding or annualized claims. Do not use the same test results to tune
the candidate set repeatedly; reserve an untouched final holdout.

The Rust integration tests use synthetic history; no actual market data was
downloaded, no sustained real-market profitability established. This research
path does not remove the durable forward journal capacity or implement
incremental long-running account state.
