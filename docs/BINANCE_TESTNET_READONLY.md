# Binance Spot Testnet read-only account evidence

This standalone operator probe is deliberately separate from the production
public candle archive and simulated accounts. It has no order endpoint or
production host option. The official Testnet REST contract documents
`https://testnet.binance.vision/api/v3`, signed USER_DATA GET account,
openOrders and myTrades, and millisecond timestamp/recvWindow parameters:
https://developers.binance.com/en/docs/products/spot/testnet/rest-api#account-endpoints

## Explicit local capture

Use a dedicated HMAC Testnet key with minimum permissions. Set the two
environment variables BINANCE_TESTNET_API_KEY and BINANCE_TESTNET_API_SECRET
locally, not in a committed file, command-line value, shared chat or report.
Actual key permissions must be verified separately in the broker console.
Account-level canTrade/canWithdraw/canDeposit flags do not prove key permissions.

Before the separately authorized capture, run the offline presence diagnostic
`python -S tools/broker_readiness.py --format text`. It checks both dedicated
Testnet environment variables without revealing their values, loading a secret
file or contacting the broker. Presence is not authentication or proof of access.

```sh
python tools/binance_testnet_readonly.py capture --allow-testnet-readonly \
  --symbol BTCUSDT --trade-limit 100 --output /private/testnet-observed.json
```

Use a new filename in an existing writable directory. The CLI checks the
resolved parent and destination before constructing the authenticated reader;
exclusive publication checks them again. This is not a guarantee against
concurrent filesystem changes or later disk failures.

Only GET time, account, openOrders (one symbol) and myTrades (one symbol,
at most 100 recent trades) are available. The probe bounds clock skew,
duration, bytes and row counts, uses HMAC SHA-256 signing and a 5s receive
window, refuses redirects and environment proxies, and stops on any
error (including rate limits); it never retries authentication.
Two consecutive normalized observations must be equal. The read sequence
is not an atomic broker snapshot and cannot prove that there were no
intervening changes. Recent trades are explicitly not complete history.
Exact decimal strings and fee currency are retained; no float conversion.
Raw UID, client order ID, API keys, raw responses and signed URLs are
not retained. The account reference is a keyed UID digest; rotating the
secret requires explicit re-baselining. Evidence is private mode 0600,
fsynced and exclusively published. Keep its digest separately.

## Offline comparison

```sh
python tools/binance_testnet_readonly.py compare \
  --expected /private/independently-reviewed-expected.json \
  --expected-sha256 EXTERNALLY_RETAINED_EXPECTED_SHA256 \
  --observed /private/testnet-observed.json \
  --observed-sha256 EXTERNALLY_RETAINED_OBSERVED_SHA256
```

Compare two independently digest-pinned canonical files from the same
account and symbol/limit. Both external digests are now required by the
CLI, a deliberate change from the previous single-digest interface.
The shared bounded reader refuses hard links, final symlinks, special
files and detected file identity/size/metadata changes around a descriptor
read. It requires Unix no-follow/nonblocking open support. The result
binds both verified digests; this is consistency, not broker authentication.
The local directory must remain trusted. Refuse invalid schema, changed
identity, overlapping/reversed times, clock regression and stale/future
evidence. Compare all nonzero asset balances, the selected symbol's
open orders, recent trades including fee denomination and account flags.
Report only missing, unexpected and changed counts; no auto adjustment.
An exact match is merely a scoped comparison, not full broker-ledger
reconciliation, not authentication of retained files, and never approval
to submit. A legitimate new trade or testnet reset can cause a difference.
Unknown or incomplete evidence needs independent operator investigation.

The tests exercise injected HTTP responses and signatures without network.
Actual Testnet credentials and response validation are still an operator
integration gate. No real/testnet order is ever sent by this tool.
