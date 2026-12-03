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
- A private, dedicated, initially empty intent journal and a stable private
  account state directory are required. Reserve the exclusive account attempt
  guard and persist journal uncertainty before the single matching POST.
  Never replace or reset either to bypass uncertainty.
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


## Read-only terminal-order evidence

The separate `tools/binance_live_spot_evidence.py` module captures a terminal
order and its executions using signed GET requests only. Supply the original
plan and its independently retained SHA-256, the original uncertain journal,
and, if available, the acknowledgment file and its independently retained
SHA-256. The command's `--help` describes the input and output paths.

It verifies the order's identity, side, requested quantity, limit price,
exchange timestamps and terminal status. The order-specific `myTrades`
query is bounded to 1,000 rows; a saturated response is refused rather than
assumed complete. Two matching observations of account, order and executions
are required. Duplicate or mismatched executions, wrong-side fills, fills
outside the limit price, incomplete quantities and conflicting cumulative
quote totals are refused. Exact rational arithmetic produces the executed
quantity, gross quote amount, commissions by currency and net movements by
asset. Commissions paid in a third asset are retained separately.

A lost acknowledgment can be investigated by client-order ID and the retained
plan. A successful report establishes only consistency of the observed,
order-scoped evidence. It does not prove that the original local request
caused the observed order, that the retained files are independently
authenticated, or that actual account balance changes match the inferred
movements. It does not compute realized P&L, mutate the order journal,
authorize a retry, or authorize another order. Keep the journal uncertain
until independent balance/fee/position reconciliation and operator review.
All account reads in the tests are synthetic; real account authentication
and the full lifecycle remain unverified.

API reference:
https://developers.binance.com/docs/binance-spot-api-docs/rest-api/account-endpoints


## Pre-order and post-order balance comparison

Before any separately approved order, the read-only
`tools/binance_live_balance_review.py` command can capture two equal
account observations tied to the digest-pinned plan and the empty local
journal. All-symbol open orders must be empty. The baseline records the
nonzero free and locked balances and a bounded observation interval.
Keep its digest independently; the file contains private account data.

The existing terminal evidence CLI accepts optional `--baseline` and
`--baseline-sha256` together. A successful capture checks the baseline
identity, digest, time ordering and account update timestamp, requires no
visible open orders during the terminal observations, and compares all
asset totals (free plus locked) against the exact order-scoped movements.
Unexpected movements in unrelated assets and mismatched commissions are
visible. A consistent report with differing balances returns exit code 3;
invalid or unverified evidence returns 2. With no baseline the comparison
is explicitly null. Neither exit 0 nor a matching comparison proves
complete ledger reconciliation, excludes other offsetting account events,
or authorizes another order. The journal remains uncertain and unmodified.
This conservative comparison may refuse a no-fill terminal order when a
post-order account update cannot be independently established.

The new regression cases use synthetic before/after balances, demonstrate
an exact match and an unrelated asset discrepancy, and refuse a bad digest,
incorrect temporal ordering or a baseline created after submission.


## Strategy signal and portfolio risk review

`tools/spot_signal_risk_review.py` bridges the existing Python MA crossover
strategy to the verified public candle archive without invoking an order API.
The prior complete moving-average window seeds the strategy; only a fresh
crossover on the final closed bar is considered. A startup trend is not
treated as a new crossover. The supplied archive head must match before and
after the read, and stopped, stale, future or gapped inputs are refused.

The policy and risk snapshot are independently digest-pinned JSON inputs.
All fields must be supplied explicitly by the operator; the module does not
select a strategy, order size, risk tolerance or market. For policy schema,
see POLICY_FIELDS in the module. It requires base asset, interval, strategy
identity, fast/slow periods, maximum order budget, aggregate and per-asset
exposure caps, daily loss and peak drawdown limits, modeled fee buffer,
maximum age and maximum price deviation in basis points. The risk snapshot
schema is STATE_FIELDS; it contains account reference, observation UTC day
and time, independently supplied start-of-day and peak equity, normalized
free/locked balances, one current USDT mark per nonquote holding and the
requested base asset, unresolved order count and operator STOP state.

The screen uses exact rational arithmetic for portfolio exposure, order
budget, fee reserves and projected equity. It refuses incompatible signal
direction, missing holdings, insufficient cash, excessive concentration,
daily loss, drawdown, locked balances, unresolved orders, STOP and
inconsistent prices. The fee buffer is a hypothetical quote-denominated
stress allowance, not a verified broker fee or a binding exchange-side cap.
Sell proceeds may differ from limit-price notional. The module is not an
emergency liquidation system.

Run its CLI with `--help` for the required archive path, archive head, policy
path/hash, risk snapshot path/hash, operator-supplied side, quantity, limit
price and private existing output directory. Each review identity binds the
account, market, strategy configuration and closed-bar time; publishing
uses exclusive creation, refusing a second result at the same path even
after restart. Keep the same output directory and preserve all receipts.
This does not provide broker idempotence, global deduplication across
directories/strategies or a persistent worker cursor.

A return code of 0 denotes a manual review candidate only, 3 a valid blocked
review, and 2 refused input or output. A candidate does not authorize
`prepare`, `submit`, automatic risk promotion or another order. The risk
snapshot, marks, external cash flows and account histories are not
authenticated by this tool. It does not connect to the live adapter or use
credentials. A verified broker-bound portfolio ledger and independently
audited funding-adjusted equity baselines are still required before
automated execution. Regression tests use mock archive data and synthetic
balances; no actual exchange requests are sent.


## Signed read-only account and strategy-risk workflow

The separate `tools/binance_live_risk_snapshot.py` module uses a distinct
local environment pair, BINANCE_LIVE_READONLY_API_KEY and
BINANCE_LIVE_READONLY_API_SECRET. There is no fallback to trading-enabled
credentials. The transport permits only the four account/clock/permission
GET routes, rejects all POSTs, and requires the reported key restrictions
to match a read-only, IP-restricted key. The `identify --allow-live-readonly`
subcommand reports the pseudonymous reference for that key. The reference
is secret-derived and is not interchangeable with one generated using
a separate trading-enabled key.

The `capture --help` command describes the required pinned risk policy,
operator-supplied equity baseline, journal, account reference and exclusive
output path. The equity baseline has fields version (1), mode
(operator_supplied_equity_baseline), account_ref, utc_day, as_of_ms,
day_start_equity and peak_equity. It must be independently prepared and
reviewed, tied to the same read-only account reference, on the current
UTC day. The collector does not establish historical funding flows,
starting equity, peak equity or actual realized profit.

All nonzero spot assets plus the policy's base asset are marked in USDT
using public recent-trade GET requests, bounded to 16 distinct nonquote
assets. The provider trade timestamp must be current; missing, stale or
future marks are refused. Non-USDT assets without a direct public pair
are not silently valued at zero. No private key or signature is sent to
the public price host. Two matching account reads and empty all-symbol
open-order observations are required, with local journal and STOP checks.
A bounded capture is not an atomic exchange snapshot or complete account
reconciliation, and last-trade prices are not executable quotes.

Supplying the optional archive path, pinned archive head, side, quantity
and limit price together invokes the existing closed-bar strategy and
portfolio risk review within the same command. The archive is checked
before and after the account capture. The receipt includes the read-only
capture, policy/baseline hashes and review output; a candidate still does
not authorize submission or promotion. Exit 3 denotes a blocked review,
2 a refused capture, and 0 a capture or manual-review candidate only.
This is a local, one-shot workflow, not an automated trading worker.
Protect these private receipts and do not commit them.

The mock regressions are registered in the network-forbidden offline suite.
Actual key compatibility, broker authentication and availability of the
required market pairs must still be validated locally.

Official reference:
https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints


## Offline operator control center

`tools/binance_live_control_center.py` produces a private static HTML review
from an integrated risk capture (with the optional strategy-review arguments),
the independently pinned policy and equity-baseline files, and the retained
local candle archive. The CLI requires all three file paths and their SHA-256
digests, plus the archive and a new HTML output path. See `--help` for argument
names. It performs no broker request and requires no credentials.

The control center verifies the entire local archive hash chain and the
original closed-bar prefix, then recomputes the saved strategy and risk review
at its original evaluation time. A mismatch is refused rather than displayed
as a valid review. Asset totals use exact rational arithmetic, rounded toward
zero to at most eight decimal places for display only. The report shows
observed free/locked balances, estimated USDT asset values, exposure, modeled
loss and drawdown, review reasons, unresolved-order count at capture, and
input hashes. These estimates are not authenticated equity or realized P&L.

A stale observation, stopped/degraded archive, UTC-day change, or later
archive bar is labeled historical. Even a recent observation is not a
current account check or an execution approval. Replaying an old prefix does
not require rolling back the archive. Reports contain private financial
information: retain them locally; do not commit or publish them. The output
is exclusively created with private permissions, has a restrictive content
security policy, and contains no JavaScript, external resources or order
controls. The digest checks establish retained-file consistency, not broker
origin or the accuracy of operator-supplied funding baselines.

Regression coverage is included in `test_binance_live_risk_snapshot.py`:
review replay, inconsistent metrics, unsafe flags, stale/stopped observations,
advanced archive prefix verification, bad digests and no-overwrite behavior.


## Offline fee-adjusted FIFO execution accounting

The terminal evidence writer now emits schema version 2. When a pre-order
baseline is supplied it also retains the normalized post-order account
and the empty all-symbol open-order observation. These private balances
allow independent recomputation of the reported balance comparison.
Version 1 evidence does not contain enough post-account detail for the
new accounting review and is refused, rather than silently migrated.

`tools/binance_live_fifo_review.py` performs a bounded, offline replay.
It requires an independently pinned, canonical JSON manifest with mode
`offline_spot_fifo_manifest`, version 1, 2 or 3, account_ref and a chronological
orders array. Each entry contains plan, baseline, evidence and ack. Each
non-null reference is an object with file (a unique simple JSON filename
in the manifest directory) and sha256. Ack may be null when the original
acknowledgment is missing; the report explicitly records whether all
acknowledgments were correlated. Retain the original file bytes and their
independent digests, and keep the manifest and receipts in private storage.
The CLI requires --manifest, --expected-manifest-sha256 and --output.

The review independently recalculates terminal order totals and the
pre/post account comparison before accounting. It requires a continuous,
nonoverlapping, single-account balance chain. Version 1 requires positive
USDT cash and no existing nonquote inventory, and refuses nonzero third-asset
commissions. Version 2 optionally carries existing inventory as described
below. Version 3 adds declared cash flows. All versions refuse missing
cost basis, locked balances, inconsistent account
identity, duplicate order or trade IDs and unexplained asset changes.
The scope is at most 64 orders and 4,096 executions;
it is not a complete broker trade-history importer.

FIFO lots are based on actual quantities and quote amounts in the retained
evidence. For buys, base-asset fees reduce acquired inventory and quote
fees increase cost. For sells, quote fees reduce proceeds and base fees
consume additional inventory cost. Exact rational arithmetic preserves
nonterminating proportional cost allocations. The JSON includes exact
numerators and denominators, eight-decimal truncated display values,
per-asset commissions, remaining inventory cost and indicative FIFO
realized P&L. Cash plus remaining cost minus initial cost basis (initial
cash plus opening inventory cost) minus declared net funding must equal
the sum of realized P&L.
No current price or unrealized P&L is inferred.

These calculations assume the supplied execution and balance sequence is
complete for the reviewed scope. Matching balances do not prove that
offsetting external activity did not occur. The tool does not independently
authenticate the source, establish funding flows, reconcile the entire
broker account, calculate taxable profit or authorize another order.
It never imports credentials or requests network access, and publishes
only a new private output file. Do not use a new journal to bypass any
unresolved order. The tests use synthetic fixtures only.


## Offline marked portfolio P&L

`tools/binance_live_pnl_review.py` replays the pinned FIFO manifest and
independently recomputes the integrated risk capture against the retained
candle archive, policy and equity-baseline inputs. It then checks the exact
cash and every nonzero inventory quantity against the stored account
balances, refusing missing marks, unexplained holdings, locked assets or
a capture/mark that predates the final execution evidence.

The trading-enabled and read-only keys use separate secret-derived account
references. They cannot be equated from these local files. An independently
pinned, canonical operator assertion is required with exactly these fields:
version (1), mode (`operator_asserted_spot_account_binding`), fifo_account_ref,
readonly_account_ref, manifest_sha256 and capture_sha256. The assertion must
refer to the exact files being reviewed. It is not authenticated account
binding; the output permanently records that limitation.

The calculation uses exact rational amounts from the FIFO replay, not
rounded dashboard values. Unrealized P&L is the marked inventory value
less remaining FIFO cost; total indicative P&L is realized plus unrealized.
The cash plus marked inventory minus initial cost basis minus declared
net funding identity must also agree. The output provides exact values and up to eight decimals of
truncated display values. Returns are conditional on the supplied origin
and balance chain. With opening inventory, the displayed ratio is a
cost-basis return, not a return over the review period. Historical/stale
observations remain labeled as such.
No current market value, complete funding history, actual profit,
future exit costs or tax treatment is independently established.

Use the CLI help for the required --manifest, --capture, --policy,
--baseline, --binding and --archive inputs. Each JSON input requires its
independently retained corresponding --NAME-sha256 digest.
The --output path must be new; --format json (default) publishes the
calculation and --format html adds a private performance section to
the offline Control Center. Neither mode accesses the network or
enables orders. Never publish the private files or use the report as
authorization to trade.


## Existing holdings and nonquote commission assets (manifest v2)

The version 1 manifest remains compatible and retains its cash-only origin
and commission-asset restrictions. Version 2 adds exactly one required
`opening` reference, with a unique simple JSON filename and independently
retained SHA-256 in the same private directory as the order evidence.
The opening file must be canonical JSON with the following structure:

- version: 1
- mode: operator_supplied_opening_lots
- account_ref: the same account reference as the order manifest
- as_of_ms: exactly the first order baseline's started_ms
- lots: a chronological list (at most 4,096) of acquisition lots, each with
  sequence (consecutive integers beginning at 1), asset (non-USDT),
  acquired_ms (positive UTC milliseconds no later than as_of_ms),
  quantity and cost_usdt (canonical positive decimal strings).
  The latter is total historical acquisition cost, not per-unit price.

The declared quantities must reproduce every nonquote asset in the first
pre-order balance snapshot exactly. No missing basis is substituted with
zero or a market price. Zero starting cash is allowed if the total positive
cost basis is established by the supplied lots. The sequence establishes
FIFO ordering even for equal acquisition timestamps. These inputs are
operator assertions; digest verification does not authenticate acquisition
history, cost basis or external funding.

Version 2 also allows a nonzero commission in a third asset only when
sufficient FIFO lots of that asset are present. It consumes the corresponding
carrying cost and recognizes that amount as an expense attributed to the
traded asset's indicative realized P&L, including on purchases. The separate
third_asset_fee_cost_usdt field reports this book-cost expense by fee asset.
This convention is not contemporaneous market valuation, tax accounting,
or evidence of the actual fee's USDT value. It is intentionally explicit
and never selected automatically for a legacy manifest.

The total initial cost basis is initial cash plus the opening inventory
cost. In the valuation report the denominator is that cost basis, not
the marked equity at the beginning of the observation interval. Thus the
ratio can include price changes before the interval and is labeled
accordingly in the HTML. No period return, tax result, actual profit,
complete funding history or opening cost basis is authenticated.

Tests exercise ordered opening lots, zero-cash holdings, third-asset fee
consumption, exact cost identities, mismatches, pinned v2 inputs and the
integrated JSON/HTML valuation. Actual account data and orders are not used.


## Declared USDT cash movements between orders (manifest v3)

Version 3 of the FIFO manifest requires the additional `funding` reference
and an `opening` field, which may be null for a cash-only origin or a
pinned opening-lots reference as in version 2. Versions 1 and 2 retain
their prior strict balance-chain behavior, refusing unexplained movements.
The new funding reference is a unique simple JSON filename and an
independently retained SHA-256 digest. It must contain canonical JSON:

- version: 1
- mode: operator_asserted_usdt_cash_flows
- account_ref: the account reference of the execution manifest
- events: a nonempty chronological list of at most 1,024 entries, each
  containing sequence (consecutive positive integers starting at 1),
  event_id (unique simple identifier), time_ms (positive UTC milliseconds),
  kind (deposit or withdrawal), and amount_usdt (canonical positive decimal
  string, representing the net cash amount entering or leaving the account).

Each movement must occur strictly after the previous terminal evidence
capture finished and strictly before the next pre-order baseline started.
The engine applies only the declared movements, checks cash sufficiency
for every withdrawal and requires exact equality with the next observed
balance for every asset. It refuses duplicate event identities, wrong
amounts, missing or out-of-window events and unrelated inventory changes.
Cash flows before the first baseline or after the last terminal evidence,
non-USDT transfers and movements concurrent with order execution remain
unsupported. The file is a local operator assertion: matching the observed
gaps is not verification of exchange funding history or of its completeness.

The ledger reports deposited, withdrawn and net funding separately from
realized P&L. The marked portfolio additionally checks that final equity
minus initial cost basis minus net funding equals total indicative P&L.
The dashboard displays the declared movements separately. Whenever any
external cash movements are present, even if they offset exactly, the
percentage return is null and labeled unavailable: marked equity at the
individual flow times is not available for a defensible time-weighted
return. No external funding history, actual profit, or live execution
permission is established. The funding replay never transfers assets or
makes network requests.

Regression coverage includes nonzero and net-zero funding, wrong amounts,
duplicate identities, observation boundaries, insufficient cash, unexplained
nonquote holdings, missing digests and combined opening lots/third-asset
fees. All test data are synthetic.


## Read-only recovery and local cross-key account identity

The account and query CLI paths in the draft adapter, and the pre-order
balance and terminal evidence CLIs, now use `ReadOnlyEvidenceClient`.
Its transport rejects every non-GET request before reaching the HTTP
opener, including inherited test-order and matching-order methods.
It preserves the existing secret-derived account reference, so the
original trading-enabled key is still needed for evidence bound to that
key. This is defense in depth, not a reduction of the actual key's
exchange permissions. The risk snapshot uses a stricter GET allowlist
and separately verifies read-only key restrictions.

`tools/binance_live_account_binding.py` can prepare the existing
account-binding assertion for a pinned FIFO manifest and risk capture.
It requires the corresponding manifest and capture SHA-256 digests,
a new private output path and explicit read-only opt-in. It uses two
distinct local credential pairs, the trading-enabled and read-only
pairs already described above, but both transports are GET-only.
It replays the manifest before contacting the exchange and compares
each live key-derived reference to the retained input. Two observations
under each key must report the expected key permissions, the same
exchange UID, identical normalized account state, empty open orders,
and bounded, consistent clock readings. Any discrepancy refuses output.
The raw UID is compared only in process memory; it, API keys, and secrets
are not included in the saved binding.

A matching local observation does not independently authenticate
historical evidence, prove that earlier trades belong to the account,
or establish full funding history. The result deliberately retains the
original operator-assertion schema, and the offline PnL report continues
to set same_broker_account_authenticated and actual_profit_verified to
false. No order is sent and no journal is reconciled by these tools.
Review the exact account references and pinned inputs before retaining
the local assertion. Actual account access and permissions remain
unverified until the operator runs the local workflow.

The network-free regressions test both GET-only recovery paths and
the cross-key identity review, including inherited POST refusal,
wrong account, changed balances, open orders and unsafe permissions.


## Fail-closed account attempt guard

The draft submit operation additionally requires an explicit `--state-dir`.
It must be a pre-existing, non-symlink local directory owned by the current
operator with mode 0700. Use one stable directory for the account and retain
it across process restarts. The key-derived account reference identifies a
single attempt marker in that directory.

After the exact plan has been confirmed and revalidated, the adapter
exclusively publishes and fsyncs the marker before reserving the intent
journal and before any matching-order POST. A competing plan using the same
account reference and directory cannot reserve another attempt, even when
using a different journal or client order ID. Any existing marker (including
an unreadable or malformed one) blocks the attempt. The marker remains after
an ACK, missing ACK, journal failure, stop, expiry or interrupted process.
There is intentionally no reset, release or automatic reconciliation command.
An ACK is not a fill and a local guard does not cancel an in-flight request.

The guard is not exchange-wide idempotency, account-level risk enforcement or
a distributed lock: another directory, API key rotation, another host or a
noncooperating process is outside its scope. It is a conservative one-shot
local trial boundary, not a continuous trading engine. Trusted local storage,
exclusive account operation and independent external reconciliation are still
required. Never remove the marker, choose a new journal/state directory or
rotate credentials to bypass an unresolved attempt.

The account-permission parser now requires all expected permission fields,
including disabled FIX trading and FIX read-only access. Only documented
timestamp metadata is accepted in addition to those fields; missing, unknown,
nonboolean or overly permissive capability fields refuse the operation.
This deliberately conservative policy may reject an otherwise usable key
when the exchange response changes; investigate the official contract and
do not weaken the check as an operational workaround. Plans also require an
exact field set, as well as canonical terms and a pinned digest.

Official API permission reference:
https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/account

Network-free regression coverage includes an ambiguous ACK followed by an
attempt in another journal, two competing approved mock plans sharing a
state directory, private-directory and plan-schema refusal, and missing,
unknown or overly broad key permissions. No real account or funds were used.
