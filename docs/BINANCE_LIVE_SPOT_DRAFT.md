# Production spot execution — draft, not released

This branch adds a prototype for the production Binance Spot API. It is not
approved for live operation or deployment, and does not change the main
branch's production readiness gates. No real credentials or orders were used
during development. Verify the exact-head CI, actual Testnet lifecycle,
independent economic reconciliation, security review and operator readiness
before any real-money trial.

## Scope

- Fixed production HTTPS host and signed HMAC requests.
- Separate live credential variables: BINANCE_LIVE_API_KEY and
  BINANCE_LIVE_API_SECRET. Never commit or share values.
- Read-only account inspection and key-permission checks.
- Operator-supplied USDT spot limit IOC order only; no leverage, withdrawals,
  strategy worker or automatic retry.
- Preparation uses the production test endpoint, which does not send an
  order to the matching engine.
- Submission is a separate explicitly opted-in, interactive local action
  requiring the complete plan digest. A plan expires after five minutes.
- A private, dedicated, initially empty intent journal is required. Persist
  uncertainty before the single POST. Never replace or reset the journal
  to bypass uncertainty.
- Acknowledgment is not proof of fill. Read-only client-order-ID lookup
  verifies returned order terms but does not reconcile fees or account equity.

The explicit gross notional cap excludes fees. Free balance, key restrictions
and currently visible orders are checked again before transmission. Neither
these checks nor a successful test request guarantees future acceptance,
execution price, liquidity or risk protection. There is no continuous
strategy execution, aggregate portfolio risk enforcement, authenticated
complete fill reconciliation or automatic activation.

## Developer verification

Run the focused network-free regression module:

    python -m unittest discover -s apps/server/tests -p test_binance_live_spot_draft.py

The tests use an injected fake HTTP transport and synthetic keys only.
Run the full offline suite and CI separately. The draft must not be merged
or operated as a completed system until the outstanding production gates
are independently reviewed.

The local CLI help lists the account, prepare, query and submit operations.
The account and query operations are read-only; prepare validates without
matching; submit can spend actual funds and is deliberately not a default
or automated workflow. The operator must first verify applicable local
availability and rules, configure least-privilege keys locally, and approve
the exact order after reviewing its terms and risks.

Official references:
https://developers.binance.com/docs/binance-spot-api-docs/rest-api/trading-endpoints
https://developers.binance.com/docs/binance-spot-api-docs/rest-api/account-endpoints
https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/account
