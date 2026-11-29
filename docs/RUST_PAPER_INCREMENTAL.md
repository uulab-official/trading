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

The 16,384-event cap, full in-memory event index and historical orders
are still retained. This avoids replaying old events on every append,
but does not implement unbounded or compacted journals. No measured
production throughput claim. No exchange connection or live execution.

Tests: `cargo test --locked --test paper_incremental_test`.
