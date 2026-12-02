# Terminal Spot Testnet order observations

This additional read-only collector supports explicit symbol/order-ID lookups
for orders no longer visible in the open-order list. It uses the documented
signed USER_DATA GET /api/v3/order on the fixed Spot Testnet host:
https://developers.binance.com/en/docs/products/spot/testnet/rest-api#query-order-user_data

No order submission, cancel, transfer, generic signing interface or production
host is available. Use dedicated read-only Testnet credentials in a private
local environment. Never put credentials, actual order IDs, account evidence,
or signed request URLs in Git or chat.

```sh
python tools/binance_testnet_order_evidence.py --allow-testnet-readonly \
  --order SYMBOL:ORDER_ID --output /private/terminal-orders.json
```

Repeat the order argument for at most four reviewed lookups. Only numeric
exchange order IDs and explicit uppercase symbols are supported; no client
order ID is accepted. The collector checks server time and performs two equal
normalized observations of the account and requested terminal orders. It
refuses nonterminal orders, inconsistent cumulative fill/quote quantities,
changed observations, unsupported order types and unavailable historical
amounts. Quote-quantity orders are intentionally excluded from this initial
scope. Terminal status alone is not complete lifecycle evidence.

The output is exclusive and mode 0600, with exact decimal quantities and a
keyed account reference compatible with the existing Testnet observers.
It omits raw account UID, account balances, client order IDs, API keys,
raw responses and signed URLs. Retain the digest independently; the shared
descriptor-based reader verifies it before validating the canonical evidence.
The CLI prints only the count, digest and non-authorizing status fields.
This is a bounded observation, not an atomic broker snapshot; no automatic
retry, account-history completeness or verified key permissions are claimed.

The collector does not automatically resolve missing terminal lifecycle evidence,
reconcile a ledger, or permit live trading. The separate offline subset
review below checks independently retained observations. Actual authenticated Testnet response
verification requires an operator-provisioned account and has not been
performed by the synthetic tests.

```sh
python -m unittest discover -s apps/server/tests -p test_binance_testnet_order_evidence.py
```

## Offline terminal subset review

Use four independently digest-pinned observations: the existing three
balance/coverage inputs and one later terminal-order capture.

```sh
python tools/binance_testnet_terminal_review.py \
  --before /private/before.json --before-sha256 BEFORE_DIGEST \
  --after /private/after.json --after-sha256 AFTER_DIGEST \
  --coverage /private/coverage.json --coverage-sha256 COVERAGE_DIGEST \
  --terminal /private/terminal-orders.json --terminal-sha256 TERMINAL_DIGEST \
  --output /private/terminal-review.json
```

The terminal capture must follow coverage and have the same keyed account
reference. Its explicit order IDs must exactly match scoped opening orders
or guarded interior trade orders absent from the closing open-order list;
an order still open in coverage is refused. A new order must have been
created inside the guarded interval, and its terminal update must also
lie strictly inside that interval. For a previously visible order, compare
immutable terms and exact changes in cumulative base and quote amounts
against interior trades, including side and time. Missing opening history,
later terminal updates and mismatches do not produce a match.

The private result binds all four digests and distinguishes balance
consistency from terminal subset consistency. A zero exit is only a
combined match of those two scoped checks; remaining visible orders are
not reviewed here. No full lifecycle, authenticated origin, key permissions,
complete trade history, fresh account status or operational approval is
established. The existing balance/visible-order report is not overridden.
