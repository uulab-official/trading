# Manual Spot Testnet order submission

This is the first matching-engine submission adapter, not a real-money trading
service. It targets only `https://testnet.binance.vision`, with virtual funds.
There is no production endpoint, scheduler, automatic strategy promotion,
withdrawal route, or automatic order retry.

Before use, verify the exact commit's CI, independently review the adapter and
create an isolated Testnet account/journal. Do not reuse production credentials
or a journal shared with another account. Store the Testnet credentials only in
local environment variables `BINANCE_TESTNET_API_KEY` and
`BINANCE_TESTNET_API_SECRET`; never commit them or paste them into chat.

## Operator workflow

1. Obtain an authenticated read-only snapshot using the existing Testnet reader.
   Independently confirm the account reference, available virtual funds and
   current exchange symbol/quantity/price rules.
2. Prepare a dedicated existing journal for that account, using
   `OrderIntentJournal`. Keep the journal in a private local directory.
3. Choose explicit order terms and a unique client ID. Use a new private path
   for each plan and acknowledgment. The gross notional cap excludes fees.
4. After reviewing the code and passing tests, explicitly invoke:

```sh
python tools/binance_testnet_submit.py \
  --allow-testnet-order \
  --base "$BASE_ASSET" --side "$SIDE" \
  --quantity "$ORDER_QUANTITY" --price "$LIMIT_PRICE" \
  --max-notional "$GROSS_CAP_USDT" --client-id "$UNIQUE_CLIENT_ID" \
  --expected-account-ref "$ACCOUNT_REF" \
  --journal /private/testnet/intent.sqlite \
  --plan-output /private/testnet/plan.json \
  --ack-output /private/testnet/ack.json
```

The script accepts USDT-quoted spot limit IOC orders only. It checks clock,
account binding, available balances, no outstanding visible orders and explicit
notional cap. It sends the exchange's test-order request first. After the
test-order response is validated, it saves the plan, atomically reserves a
new-only client ID, and marks the intent uncertain before sending one
matching-engine POST. A local journal-name-plus-`.STOP` marker prevents
further submission if observed before that POST. It cannot recall an in-flight
request. No account flag is interpreted as proof of key permissions.

A successful ACK is not a verified fill. The journal intentionally remains
uncertain even after a successful acknowledgment, blocking new submissions in
that journal until independent reconciliation. A timeout, malformed response,
process interruption, or failed output write does not permit a retry.
Inspect the exchange by client ID or order ID and independently reconcile
executions, balances, commissions and any partial fill. Do not reset or replace
the journal to bypass uncertainty. The current adapter does not automatically
reconcile or handle cancellation. It is not a continuously running bot.

## Verification

Mock tests are in `apps/server/tests/test_binance_testnet_readonly.py` and
`packages/core/tests/test_order_intent_journal.py`; run the existing offline
test suite. Actual Testnet authentication, submission, fee/balance/partial-fill
reconciliation and CI still require validation. No real-money authorization
is implied by this code.

Official reference:
https://developers.binance.com/docs/binance-spot-api-docs/testnet/general-info
https://developers.binance.com/docs/binance-spot-api-docs/rest-api/trading-endpoints
