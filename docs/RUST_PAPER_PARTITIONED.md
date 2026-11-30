# Experimental active partitioned paper journal

This is a separate local storage backend for deterministic paper accounting.
Unlike the portable segmented logical backup, it supports appending new
events after sealing earlier ones. The original v1 SQLite store, forward
CLI, supervisor, dashboard and full-session recovery remain unchanged.

## Storage and commit contract

The private Unix directory contains `catalog.sqlite` (WAL/FULL) and a
`segments/` directory. The catalog records account identity, global v1
journal head, committed segment descriptors and a bounded active tail.
At most 1,023 unsealed events remain in SQLite after a successful commit.
Each complete 1,024-event segment is a canonical, immutable-by-policy JSON
file named by its first global sequence and SHA-256. It retains the same
v1 global event hashes, IDs, exact economic state, open orders, sticky risk
and account identity; no account reset, pruning or balance carry-over guess.

A pinned writer checks catalog data_version, head and sealed file metadata.
It stages new economic events before storage, upgrades the same SQLite
WAL read snapshot to an exclusive writer transaction, and writes the
new events. If a segment becomes complete, it writes and fsyncs a private
staging file, publishes via exclusive hard link, validates its bytes and
fsyncs the directory **before** recording its descriptor and removing the
sealed tail rows in the catalog transaction. The transaction includes the
head compare-and-swap and bounded tail readback. A crash before catalog
commit may leave an unreferenced file; it is not an accepted event. An
identical orphan may be reused on the exact append retry. A conflicting
file fails closed; no automatic deletion or promotion of orphan files.
Preserve and independently inspect unreferenced files during recovery.

After startup full audit, the writer keeps a verified economic ledger in
memory, including accepted event and order indexes. Each append is bounded
to 1,024 events, exact historical segment retries are no-ops, and any
external catalog commit, file metadata change, canceled or failed append
invalidates the handle. Reopen with a retained checkpoint and full replay.
A read-only verifier audits every referenced file, canonical event, digest,
sequence, economic transition and active tail at the exact retained head.
The cached check is not an adversarial raw-file tamper guarantee; use an
exclusive, trusted local filesystem, periodic independent full audits and
separately retained anchors. Do not manually edit segment files or catalog.

## Migration candidate and independent audit

Use the same private config/checkpoint JSON as the existing paper-journal
command. Obtain the head independently from an audited v1 account.
Stop its owner before making a migration candidate.

```sh
trading-server paper-partition --mode migrate --input /private/anchor.json \
  --database /private/account.sqlite --directory /private/partition-candidate
trading-server paper-partition --mode verify --input /private/anchor.json \
  --directory /private/partition-candidate
```

Migration requires the exact v1 source head, reads it without economic
mutation, creates a new destination only, appends the same accepted events
in bounded batches and independently verifies the final head and full
account state. It never replaces the original DB. A partial candidate
is not automatically resumed or promoted. Verify accepts no database
argument, requires an exact independently retained head, and never appends.

## Current scope and limits

The new library exposes create/open/append/checked_state/verify. Its finite
resource limit is 1,048,576 events, separate from the 196,608-event v1
limit; only the active SQL tail is bounded independently of total history.
The complete accepted event/order indexes still grow in memory, and restart
replays all committed history. Segment backup replication, retention,
compacted verified snapshots, crash testing on the operator filesystem,
and integration with the forward stream/supervisor/dashboard are separate
work. This is NOT an unbounded live account, a production database
replacement or authorization to activate trading. The existing operational
path remains v1 until an independently verified migration/integration.

Regressions: `cargo test --locked --test paper_partitioned_test`.
They cover segment-boundary open orders, matching v1 hashes, duplicate
retry, conflicting orphan rollback and exact orphan reuse, external
writer/tamper refusal, stale/invalid append, migration, CLI and a synthetic
journal crossing the original event cap. No exchange or broker activity.
