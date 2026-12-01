# Offline Testnet balance-delta review

This is an additional conservative operator check, not a broker adapter,
full ledger reconciliation or a trading authorization. It never contacts
the network, submits/cancels orders or changes account state.

Retain three independently digest-pinned canonical observations created
by `tools/binance_testnet_window.py capture`, all from the same account,
key reference and explicit pair scope:

1. Before: a stable two-read account observation.
2. After: a later stable two-read account observation.
3. Coverage: a third, later observation whose closed historical window
   includes the entirety of both capture intervals plus 1,000 ms on each
   side. The maximum window duration remains below 24 hours.

Use an interval with enough room for both capture intervals and clock
margins. If any overlapping historical trade lists disagree, any trade
falls in an uncertain boundary, account time regresses, or the scope is
not covered, the tool fails closed. The same (symbol, trade ID) must also
refer to identical records across all three observations, even when their
reported timestamps lie in disjoint historical windows. The exact interior is strictly
between the earlier capture finish plus clock skew and the later capture
start minus clock skew. It includes fee movements in their actual asset.

```sh
python tools/binance_testnet_balance_delta.py \
  --before /private/before.json --before-sha256 BEFORE_DIGEST \
  --after /private/after.json --after-sha256 AFTER_DIGEST \
  --coverage /private/coverage.json --coverage-sha256 COVERAGE_DIGEST \
  --output /private/balance-review.json
```

Totals include free and locked amounts; arithmetic uses integer 18-place
units. The report lists exact observed, scoped predicted and unexplained
deltas by asset, including assets outside the selected pairs. Boundary
trades, changed account flags across any of the three captures, unscoped
open orders observed in any of the three captures, or a nonzero residual
return exit 2. These additional scope checks intentionally block review
even when the endpoint balance delta matches; they do not imply that
later account changes caused the earlier balance delta.

In addition to the balance-only `scoped_review_pass`, the report now checks
visible order cumulative fill deltas between the two account observations.
Base quantity and quote amount must match the guarded interior trades,
including side, immutable order terms and update time. A newly visible
order must have been created strictly inside the guarded interval.
Changed terms, mismatched deltas, orders absent from the closing snapshot,
and preexisting orders without an opening observation are explicitly
unverified or mismatched. A trade for a completely filled or canceled
order absent from openOrders is not terminal lifecycle evidence. An empty
trade interval cannot pass the order review.

The CLI now returns zero only for `combined_review_pass`, which requires
both the existing balance-scope checks and the new visible-order checks.
A balance-only match may therefore return 2. This is a deliberate stricter
exit contract; update automation to distinguish the two flags. Actual
terminal-order records and complete lifecycle evidence are still required.
A validated blocked report is still retained for review;
malformed inputs refuse publication. Output is private and exclusive,
with only a digest and scoped result printed. Keep each input and output
digest independently; do not put account evidence or keys in Git.
The same bounded descriptor reader as the windowed collector rejects
linked, nonregular or detected changing files before the offline review.
Use a trusted local Unix directory.

A zero residual or matching visible order delta does **not** establish complete history, atomic snapshots,
authenticated evidence origin, correct account permissions, absence of
offsetting unexplained movements, deposits, withdrawals, other-symbol
trades, resets or adjustments. No freshness or live readiness is inferred
from these offline files; independent exchange records and an actual
authenticated Testnet reconciliation remain required.

Regression command:

```sh
python -m unittest discover -s apps/server/tests -p test_binance_testnet_balance_delta.py
```
