# Partitioned paper runtime (explicit local opt-in)

The existing default v1 SQLite path remains compatible. A new or separately
migrated session may use the partitioned backend: fixed-start input bound
65,536 bars and journal bound 1,048,576 events, with at most 1,023 unsealed
events in each SQLite catalog after a commit. All old v1 event hashes,
global identities, risk state and deterministic strategy results remain
identical for the same input. Full accepted history is still retained in
memory. This is finite, not an unlimited or compacted snapshot engine.

## New session and existing migration

Use the previously documented local public archive and template. Add
`--partitioned` consistently to the supervisor, dashboard, pilot evidence,
manual session backup/review commands and Rust paper-forward/audit/stream.
Only use an empty, separate session directory for initialization:

```sh
python tools/binance_paper_forward_supervisor.py \
  --archive /private/archive.sqlite --template /private/template.json \
  --binary /private/trading-server --session-dir /private/partition-accounts \
  --start-open-ms SESSION_START_UTC_MS --partitioned --initialize --incremental
```

Then remove --initialize for future cycles. --loop is a separate explicit
operator choice. The new state identity pins the backend; default legacy
state identity remains unchanged. Rust refuses mixed v1/partitioned copies
of a strategy inside one output directory. Do not initialize or operate
two copies of the same logical account.

For an existing v1 session, stop its owner, independently retain its
complete report/checkpoints and original config, and create a separate
candidate directory. Migrate each existing account with the existing
paper-partition --mode migrate command and a per-account trusted anchor,
using the name forward-STRATEGY.partition. Verify the complete expected
historical scenario with paper-forward --partitioned --audit-only.
No automatic promotion or implicit overwrite. A manually migrated
session's supervisor state must be independently reviewed; do not discard
the original retained report. Keep the old account stopped.

## Atomicity and audit

Forward advances append batches ending at complete bar seals, even when
a storage segment boundary lies inside a bar. Every batch is atomic per
account; multiple batches and strategy accounts are NOT one distributed
transaction. On interruption the stored complete prefix may be ahead
of the last reported head. Reopen and verify every prefix against the
full immutable input and retained floors before continuing. Missing or
inconsistent accounts fail closed. The persistent stream reuses the same
verified strategy state. No changes to modeled execution assumptions.

The dashboard reads the partition catalog's global head, committed
segment descriptors, tail sequence/head and referenced file presence/size.
It labels this shallow inspection persisted_head_match_only, not full
economic replay. Deep audit replays the same input in read-only Rust.

## Recovery

Full-session backups use a separate v2 manifest for partitioned accounts,
including a standalone native catalog snapshot and only committed sealed
files, checked against their descriptors and then the exact expected
economic history. Unreferenced orphan files are not included or deleted.
Safe extraction checks fixed member names, bounds and digests. Restoration
creates a new stopped candidate and re-audits it; existing v1 bundles remain
readable. A restored catalog may be in DELETE mode for offline read-only
audit; writable open explicitly enables WAL/FULL. Daily backup receipts
use separate partitioned names and older retained floors are independently
checked against the current full reconstruction. Preserve external digest
receipts in separate storage. Bundle size limits remain finite.

Docker runs the existing synthetic recovery lab for both backends, with
no network. Rust tests cover migration, matching original heads/economics,
multi-segment append, restart, stale complete-prefix recovery, mixed
backends and crossing the old forward bar cap. Tests do not establish
real operator uptime, broker connectivity or profitability.

For reviewed whole-session migration (including supervisor state and the public archive), see [BINANCE_PAPER_MIGRATION.md](BINANCE_PAPER_MIGRATION.md).
