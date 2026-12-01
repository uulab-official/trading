# Windowed Spot Testnet read-only account evidence

Use a dedicated least-privilege HMAC **Testnet** key locally. No order
transport, production endpoint, automatic retry, or live activation is
implemented. Never put credentials or private evidence in Git or chat.

The official Spot Testnet REST documentation describes signed account and
open-order queries, and a symbol-scoped myTrades time window of at most
24 hours (limit up to 1,000). See:
https://developers.binance.com/en/docs/products/spot/testnet/rest-api

```sh
python tools/binance_testnet_window.py capture --allow-testnet-readonly \
  --pair BTC/USDT --pair ETH/USDT --start-ms START_UTC_MS --end-ms END_UTC_MS \
  --output /private/window-evidence.json
```

The same output preflight as the single-symbol collector rejects an occupied
path or missing, non-directory or unwritable parent before account access.
The final publication is still exclusive; filesystem races or disk failures
can prevent evidence retention.

Explicit base/quote mappings avoid guessing the market denomination. Up
to four symbols share one already-closed, inclusive time window shorter
than 24 hours. The tool reads all nonzero balances and all returned open
orders (including out-of-scope symbols). For each requested symbol,
myTrades responses that reach the page limit are discarded and queried
again as two disjoint inclusive time windows. A saturated single
millisecond, page/row/time budget exhaustion, duplicate identity, bad
response or rate limit refuses the complete capture. No assumption
that account trade IDs are consecutive. Two complete normalized rounds
must agree, but this is not an atomic broker snapshot, and the provider
may have reset or pruned historical records. No complete-history claim.

The private canonical evidence stores exact decimal trade quantities,
quote amounts, fee currencies, normalized balances/orders and a keyed
account reference. It omits raw UID and client order IDs. Only the
digest and counts are printed on capture. Keep the digest separately.

Compare two separately retained observations of the same account and
historical window, both pinned by their externally retained digests:

```sh
python tools/binance_testnet_window.py compare \
  --expected /private/previous.json --expected-sha256 TRUSTED_PREVIOUS_SHA256 \
  --observed /private/current.json --observed-sha256 TRUSTED_CURRENT_SHA256
```

The shared bounded descriptor reader refuses final symlinks, hard links,
special files and detected changes to file identity or metadata while
reading, even if the supplied digest matches. Use a trusted local Unix
directory. The report includes both verified input digests; neither
file consistency nor the digest proves exchange origin.

The report distinguishes changed balances, open orders and trades.
For an open order whose entire creation-to-update interval lies inside
the requested window and whose symbol is included, it compares exact
cumulative base and quote fills and side against returned trade rows.
Unscoped/out-of-window orders remain explicitly unverified; a mismatch
or uncovered order returns nonzero, without mutating either account.
The separate net trade flow per currency subtracts commission in its
actual currency, using integer 18-place arithmetic. It is not a full
balance-delta reconciliation: transfers, deposits, adjustments,
testnet resets and trades outside the requested symbols/window are not
included. An empty set is not proof of complete account history.

Run network-free regression tests with:
`python -m unittest discover -s apps/server/tests -p test_binance_testnet_window.py`.
Real Testnet authentication, key permissions, completeness and
independent broker ledger review remain required. No real or Testnet
order has been sent by this tool.
