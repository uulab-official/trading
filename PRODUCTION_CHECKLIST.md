# Production readiness gate — trading monorepo

**State (2026-11-23): LIVE TRADING IS NOT APPROVED.**

This project has an offline spot paper replay engine with deterministic
accounting and checkpoint tests. The new Upbit quotation snapshot and
append-only archive are *public market data importers*, not a validated
always-on trading service, authenticated exchange adapter, or production
order executor. The Rust and Python dashboard state paths remain separate.

No environment variable, version tag, Docker deployment, report export,
dashboard screenshot, successful synthetic run, or positive backtest return
may automatically enable live order placement.

## Gate A — research / deterministic paper

- [x] Paper-only mode, no broker credentials required
- [x] Completed-candle signal evaluation and next-available-open simulated fills
- [x] Single-symbol cash/holdings/fees ledger and bounded risk entries
- [x] Validated checkpoint resume and exclusive POSIX writer lock
- [x] Independent replay checkpoint audit (tamper refusal)
- [x] Static offline HTML report with restrictive CSP
- [x] Strict historical OHLCV CSV import and provenance
- [x] Public Upbit one-shot candle snapshot with completed-bar/staleness/gap guards
- [x] Append-only archive with overlapping-history equality checks
- [x] Linux Python 3.10/3.11/3.12, required lint and Docker verified for published `8aaaf71` ([run 44904305168](https://github.com/uulab-official/trading/actions/runs/44904305168)); every later revision still requires its own exact-head CI
- [x] Black/isort failures now block CI across packages, apps and tools; pinned direct tools and 148-file local check recorded in [quality verification](docs/QUALITY_UTC_VERIFICATION_2026_11_21.md)
- [x] Deprecated UTC clock calls removed while preserving legacy timestamp formats; timezone-independent historical request epochs regression-tested
- [x] Rust binary reuses the public library, package compiler warnings are errors, and parser-only compatibility checks cover every CLI mode; operational Rust broker paths remain unvalidated
- [x] Actual Binance historical sample checked against official public REST ([46403304067](https://github.com/uulab-official/trading/actions/runs/46403304067)); independent vendor/manual review remains separate.
- [ ] Evaluate long history and market regime diversity; remove survivorship/lookahead biases

## Gate B — continuously supervised PAPER operation (NOT complete)

- [x] Opt-in local paper supervisor with minimum poll period, atomic health, fail-closed retry threshold
- [x] Supervisor and one-shot exclusive local owner lock (including idle periods)
- [x] Restart-persistent halted heartbeat; explicit operator recovery required
- [x] Release notes forbid unverified live activation and unsafe key setup
- [x] Incremental v1-compatible checkpoint prefix hashing (local equivalence checked)
- [x] Paper risk-entry halts surfaced as risk_blocked (not healthy)
- [x] Read-only heartbeat freshness and clock-skew probe
- [x] macOS launchd paper-only template with no auto-restart after halted state
- [ ] Reliable timed ingestion with reconnect budgets, backoff/jitter, and validated multi-day runtime
- [ ] Clock-skew detection and NTP operational checks; reject stale or future prices
- [x] Bounded historical pagination to a **separate candidate** with overlap and no-gap checks
- [x] Independent backfill-candidate/previous-ledger review before manual promotion
- [x] Manual backup/candidate review excludes an active local paper supervisor
- [x] Consecutive paper failure budget persisted atomically across process restarts
- [x] Halt/operator STOP retained on immediate shutdown; failure count survives stopped/once/loop transitions; canonical data and derived-lock aliases rejected before ownership
- [ ] Operator-validated complete backfill integration for live paper supervisor (not automated)
- [ ] Crash-safe archive+strategy state orchestration and startup reconciliation
- [ ] Circuit breaker for network instability, schema drift, data gaps, bad ticks
- [ ] Single source of truth for positions, trades, and portfolio in operator UI
- [ ] User authentication, durable audit trail, external alerts, and measured SLO monitoring (local heartbeat probe exists)
- [ ] Credential-free paper environment continuously exercised for at least 2 weeks
- [x] Immutable-by-policy paper archive/checkpoint pair backup and SHA-256 manifest verification added
- [x] Optional full economic/risk replay on a backed-up paper pair, including forged balance rejection
- [x] Manual backup and candidate review require exclusive stopped-supervisor ownership lock
- [x] Full pre-capture checkpoint audit rejects tampering before altering public history
- [ ] Disaster-recovery and backup/restore drill completed (manual recovery test pending)

## Gate C — broker sandbox order lifecycle (NOT complete)

- [x] Rust master/worker reject Live configuration before runtime side effects; unimplemented adapters refuse fabricated order/account/connection success
- [x] Rust in-memory pending/order registry, UUID IDs, validated cumulative fill updates and SQLite unresolved-order restoration (not economic reconciliation)
- [ ] Rust exact cash/fee/cost-basis accounting and worker-enforced risk limits independently verified
- [x] Rust raw/combined public-feed parsing, exchange open-time/interval validation, socket ownership/explicit reconnect lifecycle and immutable candle storage verified with fixtures and loopback transport
- [x] Rust symbol/timeframe strategy isolation; duplicate/old bars do not update strategy state; public observer refuses economic execution and preserves financial records
- [x] Rust dashboard retains generation-qualified observation state; health requires recent price and heartbeat receipts, halts remain visible, and unavailable account/order views are explicit
- [ ] Rust automatic reconnect/backfill, source-time freshness, receive-silence watchdog and sustained real public-feed operation independently verified
- [x] Separate offline cash-only KRW/USD stock paper book, with whole-share fills and duplicate order safeguards
- [x] Durable SQLite stock-paper execution journal with replay, idempotence and cash protection
- [x] Saved Toss 1m JSON parser with closing-time to opening-time conversion
- [x] KRW 15:30 aggregates excluded from fixed-minute replay to avoid later-trade leakage
- [x] Opt-in Toss OAuth + read-only candle collector (code only; genuine authenticated endpoint not yet exercised)
- [x] Existing Toss access-token reuse, explicit opt-in for new issuance, and no automatic refresh/retry (mock verified)
- [x] Completed-bar MA-cross paper stock backtest with next-available-open fills
- [x] Transactional completed-bar stock strategy cursor and simulated fills in SQLite
- [x] Exact committed-cursor fill reconciliation rejects deleted or extra historical fills
- [x] Real SQLite concurrent append, cursor-write failure and abrupt process-exit recovery regressions
- [x] Mandatory independent expected-equity check inside SQLite transaction before strategy fills/cursor commit
- [x] Read-only stock paper bar-close maximum drawdown audit checked against recorded fills
- [ ] Exchange-side max loss/drawdown enforcement and independently verified live risk controls
- [x] Read-only full replay audit and static local stock PAPER HTML report
- [x] SQLite native stock-paper strategy backup with SHA-256, deep replay and non-overwriting output
- [x] Single offline crypto + stock audit command (portfolio totals intentionally unaggregated)
- [x] Local CSP-restricted static crypto + stock paper HTML dashboard from pre-audited JSON
- [x] Bundled synthetic 55-bar stock fixture and one-command end-to-end offline smoke test (executed locally on 2026-11-21)
- [ ] Test stock paper backup/restore under actual operational failures and establish RPO/RTO
- [ ] Real-time multi-asset monitoring with authenticated operators, fresh data checks and verified FX
- [ ] Validate real Toss quote credentials and feed, market calendar, operational monitoring and stock-ledger backup
- [ ] Validate actual Toss OAuth/IP allowlisting and real quote ingestion against live API
- [ ] Production-grade OAuth token reuse (one active token per client), rate-limit budgets, and 429 recovery
- [ ] Verify US/KR market calendars, stock splits, tick sizes, tax/fee schedules and FX independently
- [ ] Forward-only scheduled stock paper trading with exchange session calendar and durable strategy cursor
- [ ] Unified market risk controls across simulated stock and crypto ledgers
- [ ] Connect authenticated read-only Toss stock data to validated paper candles
- [x] KIS VTS-host-only current-price read-only probe with mock tests (actual API not yet exercised)
- [x] Pure KIS VTS limit-order preparation and unverified response classification without order transport
- [x] KIS VTS read-only daily-order observation with bounded complete pagination and private-field filtering (mock verified; actual account unvalidated)
- [ ] Validate KIS official virtual-trading API end-to-end
- [ ] Exchange-specific symbol and step/min-notional filters
- [ ] Clock and nonce, API authentication, and least-privilege credentials
- [ ] No withdrawal permission; IP restrictions where supported
- [ ] Broker reconcilation of balances, orders, trades, and fee currency
- [x] Durable offline SQLite order-intent journal with unknown-ACK state, unique client IDs, and concurrent-writer tests
- [x] Local read-only SQLite intent preflight rejects corrupt state, unresolved orders and duplicate broker IDs
- [x] Read-only journal instances refuse mutations; exact intent quantities are independent of Decimal context
- [ ] Independently verify all broker evidence identifiers against authenticated sandbox responses
- [ ] Integrate journal BEFORE network submission in a verified broker sandbox adapter (not connected yet)
- [ ] Broker idempotency: client IDs, unknown-result lookup, deduplication
- [x] Offline synthetic broker emulator and regression tests for partial fills, cancellation, lost ACK and overfill refusal
- [x] Separate durable offline stock-order event journal with exact KRW deltas, partial fills, cancellation races and duplicate delivery protection
- [x] Stock-order journal replay/hash/tail audits, concurrent writers, rollback and real process-exit recovery tests
- [x] Stock-order init/record/read-only status CLI and a 14-event synthetic lifecycle demonstration with four unique executions
- [x] Read-only comparison of audited local orders with strict saved KIS observations; mismatch, unknown, related-history and stale/future findings (no automatic reconciliation)
- [x] Private Korean static order-review JSON/HTML reports with scoped counts, escaped text, no external resources and permanent unverified/no-submit flags
- [x] Native SQLite stock-order backup, strict SHA-256 plus full-replay verification and exclusive new-path paper restore candidates preserving unresolved states
- [x] Synthetic collector-to-review-to-backup-to-restored-journal trial with deliberate discrepancy and duplicate-replay checks, without actual broker requests
- [x] One-command synthetic crypto/KRW/USD paper lab with independent audits/backups, retained reports and separate order-lifecycle/recovery trials
- [x] Offline Toss/KIS configuration-presence diagnostic with no secret values, token issuance or authentication claim
- [ ] Actual broker partial fills, cancel/replace, timeout, reconnect, and retry semantics (not connected)
- [ ] Fail-closed start: no new orders until all prior intents reconcile
- [ ] Explicit operator kill switch, exits and exposure reduction drill
- [ ] Negative testing (HTTP 429, 5xx, lost ACK, clock drift, network partitions)
- [ ] Sandbox end-to-end regression and an independent security review

## Gate D — limited live capital release (NOT APPROVED)

- [ ] A named accountable operator independently signs off Gates A–C
- [ ] Separate explicit execution flag plus out-of-band approval for live orders
- [ ] Dry-run diff: paper risk decisions vs sandbox order behavior reviewed
- [ ] Tight gross and per-order exposure budget; no leveraged/borrowed positions
- [ ] Max daily loss, total drawdown, and max order notional enforced *before* submit
- [ ] Exchange-side risk and portfolio reconciliation; reject uncertain state
- [ ] On-call response, alert escalation, rollback, and emergency shutdown documented
- [ ] Explicit maintenance windows, release canary, and audited change approvals
- [ ] Real-live first order manually supervised and verified end-to-end

## Gate E — operations (NOT complete)

- [ ] Audit records durable and immutable/reconstructable
- [ ] Backup retention and restore tests meet agreed RPO/RTO
- [ ] Monitoring distinguishes stale display from active broker positions
- [ ] Fault-injection exercises repeated across planned release versions
- [ ] Secrets never committed, echoed into logs, or copied into HTML reports

Local verification evidence: [2026-11-21 report](docs/VERIFICATION_2026_11_21.md).
Required remote CI results are recorded per commit in [GitHub Actions](https://github.com/uulab-official/trading/actions/workflows/ci.yml).

## Safe local commands (no actual orders)

```sh
python tools/offline_checks.py
python tools/offline_checks.py --include-backtest

# Requires internet; public market quotation only:
python tools/upbit_paper_archive.py --market KRW-BTC --unit 60 \
  --archive data/upbit-btc-1h-archive.json

# Offline replay of imported public candles:
PYTHONPATH=packages/core:packages/data:packages/strategy:apps/server \
python -m trading_bot.paper_runner data/upbit-btc-1h-archive.json \
  --checkpoint data/upbit-btc-1h-paper.json --initial-balance 1000000

python tools/paper_report_html.py data/upbit-btc-1h-archive.json \
  data/upbit-btc-1h-paper.json --output data/upbit-btc-1h-report.html
```

Live-market data from the old data package is deliberately unavailable.
Do not interpret the existence of older Rust/legacy bot configs or Docker
deployment scripts as authorization to trade real assets.

References: [public candle snapshot](docs/UPBIT_PUBLIC_PAPER.md),
[append-only archive](docs/UPBIT_PAPER_ARCHIVE.md),
[audited offline dashboard](docs/OFFLINE_PAPER_REPORT.md),
[checkpoint verification](docs/OFFLINE_CHECKPOINT_AUDIT.md).

## Paper operator validation (2026-11-30)

The persistent incremental strategy/ledger stream and Python supervisor are
verified by the full Rust/Python/Docker CI, including the synthetic recovery
lab. See [CI 46386097673](https://github.com/uulab-official/trading/actions/runs/46386097673)
and [incremental runtime](docs/RUST_PAPER_INCREMENTAL.md).

The separate [pilot evidence tool](docs/BINANCE_PAPER_SOAK.md) provides capacity
preflight, recurring read-only observations, periodic economic replay and an
audited SQLite evidence chain. Its regression uses a synthetic clock; it
does not establish 14 actual days of operation.

- [x] Incremental paper runtime and bounded supervised recovery verified in CI.
- [x] Pilot evidence tool passed exact-head CI ([46387644866](https://github.com/uulab-official/trading/actions/runs/46387644866)); the real pilot remains unexecuted.
- [ ] Explicitly initialize a capacity-compatible paper session on the operator host.
- [ ] Independently retain the actual market archive and evidence checkpoint.
- [ ] Complete and independently review the 14-day sampled operational window.
- [ ] Review real-market results on untouched data, including all modeled costs.
- [x] Active partitioned journal and integrated forward/backup/recovery code verified ([46557654851](https://github.com/uulab-official/trading/actions/runs/46557654851)); finite 65,536-bar / 1,048,576-event bounds remain. Compacted/unbounded state and retention policy remain unverified.
- [ ] Validate actual testnet account permissions and independently reconcile complete broker evidence.

No gate in this section enables live order placement.

Long-minute capacity extension, closed-order history optimization and integrated partitioned runtime passed CI. Actual operator validation is still outstanding.

## December 1 operational readiness update

- [x] Integrated partitioned runtime + historical research review CI: [46565418376](https://github.com/uulab-official/trading/actions/runs/46565418376).
- [x] Actual public historical three-window study executed: [46566460255](https://github.com/uulab-official/trading/actions/runs/46566460255), 1,008 BTCUSDT hourly bars. Mean independent fold returns -1, +1 and +2 basis points, positive folds 1/7, 2/7, 3/7; all three final holdouts had zero fills. Research decision BLOCKED, not proof of profitability. The ordinary CI also passed ([46566460243](https://github.com/uulab-official/trading/actions/runs/46566460243)).
- [x] Reviewed whole-session v1 to partitioned migration verified in CI ([46566145546](https://github.com/uulab-official/trading/actions/runs/46566145546)); no actual operator account was moved.
- [x] Foreground pilot operator and startup preflight PR #32 passed [46605017174](https://github.com/uulab-official/trading/actions/runs/46605017174); actual operator deployment remains outstanding.
- [ ] Run the explicitly configured paper-only pilot on the operator host with independently retained backups and anchors; complete the actual elapsed 14-day sampled window. No continuous uptime claim is made by synthetic tests.
- [ ] Validate actual broker/testnet permissions, authentication, complete scoped and unscoped reconciliation, and actual operational risk controls. No broker credentials or orders were used in these development checks.

The remaining gates cannot be established by more synthetic data or code completion alone. No automatic promotion, approval or live trading is authorized by the study or pilot.

- [x] Actual current public-data paper smoke on `bb41820`: [46568786680](https://github.com/uulab-official/trading/actions/runs/46568786680). Logged receipt: 48 BTCUSDT hourly bars, two simulated strategies, one deep-audited sample, verified backup and stopped restore. No account credentials, actual orders, profitability or 14-day duration established. Every later revision still requires its own verification.
- [x] Verify operator dashboard capacity/STOP precedence and post-observation freshness changes in PR #30 CI ([46578495052](https://github.com/uulab-official/trading/actions/runs/46578495052)).
- [x] Verify strict shared closed-bar freshness in PR #31 CI ([46578656722](https://github.com/uulab-official/trading/actions/runs/46578656722)).
- [x] Historical 14-day acceptance summary replay PR #33 passed [46605414706](https://github.com/uulab-official/trading/actions/runs/46605414706); actual elapsed paper operation remains outstanding.
- [x] Extended three-window research PR #26 passed CI ([46570927072](https://github.com/uulab-official/trading/actions/runs/46570927072)) and actual public historical study ([46570926974](https://github.com/uulab-official/trading/actions/runs/46570926974)). 2,016 hourly bars, 11/45 positive development folds, three holdout returns -110/+13/+24 bps, 11 simulated fills. Research decision BLOCKED. See [extended holdout results](docs/BINANCE_EXTENDED_HOLDOUT.md).
- [x] Research diagnostics passed exact-head [CI](https://github.com/uulab-official/trading/actions/runs/46607614936) and actual [historical research](https://github.com/uulab-official/trading/actions/runs/46607614876); no live approval.

## Follow-up research and operational status

- PR #36 historical market context and fixed doubled-cost study passed
  [CI](https://github.com/uulab-official/trading/actions/runs/46610217450)
  and [public study](https://github.com/uulab-official/trading/actions/runs/46610217589).
  Both cost profiles used identical 2,016-bar historical manifests and were
  blocked by the review policy.
- PR #37 exploratory channel candidate passed
  [CI](https://github.com/uulab-official/trading/actions/runs/46652377366),
  [public smoke](https://github.com/uulab-official/trading/actions/runs/46652377266)
  and [public study](https://github.com/uulab-official/trading/actions/runs/46652377254).
  The frozen candidate was RSI-14, not the channel strategy; overall decision
  remained BLOCKED.
- PR #38 three-window chronological follow-up passed
  [CI](https://github.com/uulab-official/trading/actions/runs/46656210612)
  and [public study](https://github.com/uulab-official/trading/actions/runs/46656210418).
  2,016 additional hourly bars; 10/45 positive development folds,
  holdout returns -28/-15/+50 bps and 16 simulated fills. Different selected
  candidates and insufficient returns keep the decision BLOCKED.
- PR #39 integrated offline Testnet readiness and output-path preflight
  passed [CI](https://github.com/uulab-official/trading/actions/runs/46657204406).
- PR #40 completed-pilot refusal and pre-cycle stop/integrity protection
  passed [CI](https://github.com/uulab-official/trading/actions/runs/46657776960)
  and [public smoke](https://github.com/uulab-official/trading/actions/runs/46657776759).

Actual account authentication, continuous operator-host running and
prospective profitability are not established by these tests. A verified
file digest is not proof of authenticated broker origin.

- PR #41 digest-pinned Testnet evidence read passed
  [CI](https://github.com/uulab-official/trading/actions/runs/46662025023).
  The combined balance/visible-order review is a stricter offline screen;
  actual authenticated order lifecycle evidence is still outstanding.


## December 3 — paper-only operational recovery release candidate

This change set is deliberately separated from draft PR #53. It does not
introduce a production order transport or change the existing execution
policy. The previously reviewed source revision `9d19ffd` passed Python
3.10/3.11/3.12, lint and Docker ([CI 47011728254](https://github.com/uulab-official/trading/actions/runs/47011728254)).
A real public BTCUSDT one-hour data smoke recorded 48 closed candles,
two simulated strategies, one deep-audited observation and a verified
stopped restore ([47013692149](https://github.com/uulab-official/trading/actions/runs/47013692149)).
That later source revision passed Python tests but its Docker job was
skipped after a formatting failure. The formatting fix and extracted
paper-only candidate require their own exact-head tests.

- [x] Fail-closed pilot startup and complete independent receipt-chain
  replay before historical sample-window acceptance (implementation).
- [x] Portable, digest-pinned pilot evidence archive, standalone SQLite
  snapshot and retained receipt-byte chain; separate from account restore.
- [x] Archive verifier rejects unsafe files, malformed or modified receipts,
  unexpected SQLite sidecars and observed mutations during audit
  (implementation and regression coverage).
- [ ] Confirm exact-head CI, including both Rust-backed Docker recovery-lab
  storage modes, and the bounded actual public data smoke.
- [ ] Exercise the actual operator host, retained backup/restore procedures,
  measured recovery times and the real elapsed 14-day sampled paper window.
- [ ] Independent research acceptance after costs; prior studies were blocked.
- [ ] Actual broker sandbox authentication and lifecycle reconciliation.

The paper-only candidate does not establish profitability or continuous
uptime, and no release, merge, image publication or live execution is
authorized solely by a successful code test.


## December 3 — paper-only release consolidation

PR #54 (operational recovery), PR #55 (customer setup) and PR #56
(operational check) passed their individual Python 3.10/3.11/3.12, lint
and Docker workflows and were merged into main. PR #54 also passed its
actual public-data smoke. References: [#54 CI](https://github.com/uulab-official/trading/actions/runs/47016777742),
[#54 public smoke](https://github.com/uulab-official/trading/actions/runs/47016777794),
[#55 CI](https://github.com/uulab-official/trading/actions/runs/47017154525),
[#56 CI](https://github.com/uulab-official/trading/actions/runs/47018117585).
The consolidated main commit is `8d85020d9a1164ba9b700ac69bba04ed1efe4c94`;
its own push CI is [47020274278](https://github.com/uulab-official/trading/actions/runs/47020274278).

The integrated public-data smoke now also checks the local operational
review and independently portable evidence archive from the same
temporary, Rust-backed paper session. It correlates the evidence head,
the actual backup digest and the historical archive manifest. This
extends bounded acceptance coverage; the new candidate must pass its
own exact-head CI and public smoke before merge. No independent host
acceptance or 14-day elapsed run is implied.

PR #53 remains a separate draft. Actual broker lifecycle validation,
real elapsed 14-day operation, independent cost-adjusted research and
release approval remain outstanding. No live trading or deployment
is authorized by these merges.


## December 4 — observation runtime and native acceptance

Verified changes integrated into main:

- [x] PR #58 — storage budget and native Python host gate; [CI](https://github.com/uulab-official/trading/actions/runs/47045082538) and [public smoke](https://github.com/uulab-official/trading/actions/runs/47045082460).
- [x] PR #59 — full-volume synthetic evidence replay on Linux and macOS; [CI](https://github.com/uulab-official/trading/actions/runs/47052712699).
- [x] PR #60 — all retained receipts checked before every paper collection cycle; [CI](https://github.com/uulab-official/trading/actions/runs/47053229002) and [public smoke](https://github.com/uulab-official/trading/actions/runs/47053229042).
- [x] PR #61 — non-root observation container and readiness check; [CI](https://github.com/uulab-official/trading/actions/runs/47054783870).
- [x] PR #62 — exclusive master ownership, private IPC, kernel worker identity, frame deadlines and child cleanup; [CI](https://github.com/uulab-official/trading/actions/runs/47060009233) and [public smoke](https://github.com/uulab-official/trading/actions/runs/47060009187).

Integrated revision: `aeaecf51e641e43bf565eb2e3dcc5d6700561828`.
The exact merged revision also requires its own push CI.

- [ ] New native macOS Rust acceptance: locked toolchain, native IPC tests
  and Rust-backed recovery with both storage modes.
- [ ] Actual operator-host acceptance and the real elapsed 14-day pilot.
- [ ] Independent cost-adjusted profitability evidence; prior studies
  remained blocked.
- [ ] Authenticated broker sandbox lifecycle validation and reconciliation.

No order permission, live release or actual trading is established by
these observations or synthetic tests. Draft PR #53 is not part of the
paper/observation runtime release.


## December 4 — integrated paper workspace acceptance

Verified source revisions already merged:

- [x] PR #63 — native macOS Rust acceptance, including both recovery
  backends; [CI](https://github.com/uulab-official/trading/actions/runs/47236599298).
- [x] PR #64 — private digest-pinned workspace preparation;
  [CI](https://github.com/uulab-official/trading/actions/runs/47238404443).
- [x] PR #65 — independent pristine workspace verification and Cargo
  executable hardlink compatibility;
  [CI](https://github.com/uulab-official/trading/actions/runs/47260091699).

The integrated revision `48e1a895842a0ebb9b6a3499ba08547259f7ade2`
passed its own [push CI](https://github.com/uulab-official/trading/actions/runs/47263387776),
including Linux Python, native macOS Python/Rust, lint and Docker.
The earlier native Rust acceptance item is superseded by this evidence.

Pending operational acceptance is distinct from passing repository tests:
actual operator-host review, physical storage and independent retention
locations, elapsed 14-day sampled paper operation, independently evaluated
net performance after costs, and any separately reviewed broker lifecycle.
No operator-host installation, live order approval or actual profitability
is established by these CI results.
