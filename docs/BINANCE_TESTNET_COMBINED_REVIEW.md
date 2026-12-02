# Combined offline Testnet scoped review

This CLI combines the existing three-observation balance and visible-order
review with optional later terminal-order evidence. It recomputes both
components from canonical source files, requires externally retained SHA-256
digests, and cross-checks the computed input identities and counts.

A terminal match can resolve only missing terminal-order evidence. It must
not override balance residuals, boundary trades, unexpected account flags,
unscoped orders, inconsistent visible-order deltas, missing opening evidence
or a lack of observed trade activity. Unnecessary or inconsistent terminal
evidence is refused. The terminal collector's maximum four explicit lookups
still applies; a larger unresolved terminal set requires a separate reviewed
process, not a truncated passing report.

```sh
python tools/binance_testnet_combined_review.py \
  --before /private/before.json --before-sha256 BEFORE_DIGEST \
  --after /private/after.json --after-sha256 AFTER_DIGEST \
  --coverage /private/coverage.json --coverage-sha256 COVERAGE_DIGEST \
  --terminal /private/terminal.json --terminal-sha256 TERMINAL_DIGEST \
  --output /private/combined-review.json
```

Omit both terminal arguments only when intentionally reviewing without
terminal evidence. A valid blocked result is still preserved. Exit 0 means
the bounded scoped checks match, 2 means valid evidence but blocked, and 3
means refusal (invalid input or failure, no successful report publication).
No credential access, broker request, order operation, live approval or
account mutation is performed. The private exclusive output binds the input
digests and retains a count-level decision, with safety flags always false.

The source snapshots are not atomic and cannot establish complete history,
key permissions, independently authenticated broker origin, or real-money
readiness. The digest proves only file consistency against an independently
retained digest. A scoped pass is not full ledger reconciliation.
