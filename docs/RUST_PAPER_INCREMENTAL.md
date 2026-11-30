# Connection-pinned incremental paper journal

The existing v1 account and event hashes are unchanged. This opt-in writer
is only for local simulated events. `PaperStore::into_incremental` consumes
a writable store, takes its dedicated SQLite connection and performs a full
economic replay, integrity check and exact schema validation. Extra schema
objects including triggers, custom indexes and tables are refused.

While the handle is alive, it reuses the verified in-memory prefix. Each
append checks the connection-local SQLite data_version and exact cached
identity/head, validates only the new suffix against staged economic state,
upgrades the same WAL read transaction to a writer and inserts the missing
rows in bounded statements. The new tail is read back and verified before
commit. The entire suffix commits in one transaction per account. Old
events and ID index are not copied to stage a batch. The cache is advanced
only after SQLite confirms commit. Exact previously committed segments
are no-ops; partial/conflicting/stale requests refuse.

A different SQLite connection committing any change (even an unchanged
head) invalidates this handle. A concurrent commit between the read
snapshot and write upgrade must fail or be detected by data_version.
Any error or interrupted future poisons the handle; discard it and reopen
with full verification, using the latest independently retained checkpoint.
Do not try to continue after an ambiguous commit using a new event ID.
Closing consumes the handle and returns its connection before closing
the pool. Use exclusive account ownership and trusted local filesystem.

This is a performance boundary, not a signature or an adversarial raw-file
tamper guarantee. SQLite data_version is connection-local and cannot be
used as a persistent external anchor. Direct file replacement, raw page
edits, hostile filesystem, and concurrent noncooperating processes are
outside this design. Independent full audit and backup stay available via
the original PaperStore paths; the cached state is labeled checked_state,
not a fresh full replay. On restart, no stored cache is trusted.

The 196,608-event cap, full in-memory event index and historical orders
are still retained. This avoids replaying old events on every append,
but does not implement unbounded or compacted journals. No measured
production throughput claim. No exchange connection or live execution.

Tests: `cargo test --locked --test paper_incremental_test`.

## Persistent strategy execution and Python supervision

`paper-forward-stream --output-dir /private/accounts [--initialize]` accepts
one compact, newline-delimited ForwardInput JSON object on stdin at a time,
and emits exactly one ForwardReport JSON line per success. Initialization
is permitted only for the first request. The process first reconstructs
and verifies all prior state using the ordinary forward path. Later inputs
must extend the exact previous bar prefix and immutable scenario identity.
If checkpoints are supplied, they must exactly match the last successful
report in the running process. Prior indicator cursors, unfilled delayed
intents, risk state and report aggregates are retained in memory. Only new
bars run the strategy and only new accepted events reach SQLite. A failed
request terminates the stream; no successful response is invented. Accounts
are still independently atomic, not a distributed transaction.

To opt into the persistent child, add `--incremental` to the existing
`tools/binance_paper_forward_supervisor.py` arguments (use the existing
documented one-shot initialization first, or pass it to initialization).
The supervisor uses an empty inherited environment, fixed executable and
subcommand, bounded NDJSON request/response sizes, and a 180-second
monotonic deadline covering each exchange. It inherits the owner lock
descriptor into the child; if the supervisor dies while a request is
processing, the child still prevents another supervisor from owning the
same session until it exits. Failed/ambiguous exchanges kill the child,
latch the existing supervisor failure state and require full reviewed
recovery. Ordinary one-shot replay and audit remain available.

The full bar prefix is still exported and validated each cycle, and the
new 24,576-bar / 196,608-event limits apply. The new route eliminates
replaying old strategy transitions and economic events within a healthy
process, not all O(history) costs. It retains historical events/orders
and full reports in memory. Restart always uses full verification, not
a trusted disk snapshot. The local 339-hour synthetic recovery lab now
exercises the persistent child and a simultaneous read-only deep audit.
No actual market uptime or throughput is claimed.

## Long-minute session capacity and completed-order history

The forward account limit is now 24,576 bars and 196,608 events. Existing v1
journal hashes and event identities remain unchanged. Research replay and
archive research limits are unchanged. Completed orders are kept in a distinct
historical map: active reservation and risk evaluation no longer repeatedly
clone or scan closed orders. Full account snapshots still include every order,
and reuse of closed order IDs or late fills/cancellations remains rejected.
Staged appends preserve completed order identity across the entire transaction.
Initial journal creation uses bounded multi-row inserts in the same transaction.

The network-free Rust regression advances 20,163 synthetic one-minute bars
through multiple stream requests and a restart with full independent audit.
This establishes a capacity test target, not measured real-market uptime or a
throughput guarantee. The new input limit is 32 MiB, supervisor report limit
128 MiB, native recovery bundle limits 256 MiB per file and 3 GiB total. The
legacy monolithic logical backup retains its independent 65 MiB byte limit.
All limits remain finite, historical order/event indexes are retained, and
raw-file tamper and out-of-process writer boundaries are unchanged. A genuinely
unbounded active journal, authenticated real market soak and broker integration
remain separate gates. Do not roll the account over by resetting initial cash,
peak equity, halt state or strategy cursor.
