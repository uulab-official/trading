# Testnet balance-delta review from independently retained evidence

The previous Testnet tool compares two observations of the same historical
query window and verifies covered open orders. This separate offline
review compares **balance totals before/after an interval** with returned
trades and commission in their actual currency. It has no API transport,
broker credentials, orders or account mutations. Actual Testnet
authentication must first be exercised on the operator's own machine.

## Collect three observations, with the same explicit pair scope

Use the existing read-only Testnet capture command documented in
[BINANCE_TESTNET_WINDOW.md](BINANCE_TESTNET_WINDOW.md). Use dedicated
least-privilege Testnet credentials locally, never in a chat, Git commit,
CI job or command-line argument. Retain each canonical capture and its
digest separately. The first and second captures provide two account
observations at distinct times. Each contains its own already-closed
trade query window, which is not the same as the balance interval.

Compute the required third query range from the two pinned files:

```sh
python tools/binance_testnet_balance_review.py bounds \
  --opening /private/opening.json --opening-sha256 TRUSTED_OPENING_DIGEST \
  --closing /private/closing.json --closing-sha256 TRUSTED_CLOSING_DIGEST
```

Use the returned exact start_ms/end_ms in a third capture with the same
pair mapping, after earliest_history_capture_ms. The interval plus guard
bands must fit the existing 24-hour maximum. The third capture contains
historical trades across both observations. The guard bands include each
observation's entire duration and the permitted clock uncertainty.
A trade in either band is ambiguous and refuses the review rather
than guessing whether the balance included it. Repeated overlapping
trade query ranges must agree exactly.

```sh
python tools/binance_testnet_balance_review.py reconcile \
  --opening /private/opening.json --opening-sha256 TRUSTED_OPENING_DIGEST \
  --closing /private/closing.json --closing-sha256 TRUSTED_CLOSING_DIGEST \
  --history /private/history.json --history-sha256 TRUSTED_HISTORY_DIGEST \
  --private-output /private/balance-review.json
```

The reviewer checks account reference, exact scope, ordering, all
returned balance assets, free+locked totals, exact 18-place base/quote
trade flows and fees, and visible open-order cumulative fill deltas.
Amounts are never rounded with floating-point arithmetic. Unknown
terminal orders, unexplained residuals, changed account flags, unscoped
orders or no observed activity block the review. An order absent from
both open-order observations is not a verified terminal lifecycle.
Matching arithmetic does not establish completeness: transfers,
deposits, withdrawals, adjustments, resets, unobserved symbols and
unreported records may still exist. No positive result approves
operation, claims atomic observations or authenticates the retained
files. The complete broker ledger remains unverified.

The private output is exclusive, mode 0600 and fsynced by the existing
publisher. It contains per-asset arithmetic and the three original
evidence digests. Stdout contains only counts, safety flags, reason
codes and the resulting digest. Exit 0 means a non-authorizing scoped
consistency result; 2 means a valid blocked finding; 3 means refused
evidence/operation. Never rerun in place over old evidence.

The eight regressions use only synthetic observations. No actual account
credentials or order submission are used in CI.
