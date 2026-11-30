# Segmented logical paper journal backup

The new `paper-journal` subcommand exports, verifies or restores one account
without creating an oversized monolithic JSON backup. It is a local,
read-only export/replay path (restore writes a NEW account file only);
it cannot place orders or activate a restored session.

The operator retains the independently trusted account configuration and
exact checkpoint in a private JSON input:

```json
{
  "config": {
    "quote_asset": "USDT",
    "initial_cash": 10000,
    "max_order_cost": 10000,
    "max_asset_cost": 10000,
    "max_assets": 1,
    "max_realized_loss": 10000
  },
  "checkpoint": {
    "ledger_id": "REPLACE_WITH_VERIFIED_LEDGER_ID",
    "head": {
      "sequence": 0,
      "hash": "REPLACE_WITH_INDEPENDENTLY_RETAINED_64_HEX_HEAD"
    }
  }
}
```

The configuration above is illustrative, not a trading recommendation.
Use the exact original account configuration and a previously retained
checkpoint (e.g. from an independently verified forward report).
Do not obtain the only trusted head from the backup being verified.

```sh
trading-server paper-journal --mode export --input /private/anchor.json \
  --database /private/accounts/forward-ma.sqlite --archive /backup/account-segments
trading-server paper-journal --mode verify --input /private/anchor.json \
  --archive /backup/account-segments
trading-server paper-journal --mode restore --input /private/anchor.json \
  --archive /backup/account-segments --database /private/restore-candidate.sqlite
```

Use a trusted private local filesystem with exclusive operator ownership.
Export refuses a pre-existing archive directory or a head different from
the requested exact head. It audits the source in a consistent SQLite
transaction, then emits sequential canonical JSON segments of at most
1,024 events (bounded by the existing 4,096-byte event limit) with
exclusive file creation and fsync. Each segment descriptor contains the
global sequence range, previous/final v1 journal hashes, byte size and
SHA-256. The canonical manifest is written last; a readback fully verifies
all files before reporting success. Partial output after failure is not
automatically deleted or promoted. Unix output permissions are 0700/0600.

Verification accepts only the deterministic file set (no user-provided
member paths, extra files or symlinks). It checks the exact independently
trusted config and final head, validates canonical encoding, segment
boundaries and byte digests, and replays every economic event across
segment boundaries, preserving original IDs, risk and v1 hashes. It reads
one segment at a time rather than a single large JSON input. Restoration
verifies all segments before reserving the new SQLite file and verifies
the resulting database transaction. The receipt records the exact
checkpoint, manifest digest and segment count. Store it independently.

The old monolithic backup API is still limited to 65 MiB; the segmented
format removes that *single-file* serialization restriction within the
new finite 196,608-event journal cap. In-memory replay still retains the
accepted event index and full account history. This is portable segmented
backup/restore, NOT active database partitioning, deletion, automatic
rollover or an unlimited account. Use the existing full-session recovery
bundle for archive/template/report/strategy recovery and keep restored
accounts stopped until independent review.

Regression: `cargo test --locked --test paper_segmented_backup_test`.
The tests use synthetic journal entries, including a sell crossing a
segment boundary, exact v1 restore, missing/reordered/tampered members,
wrong trusted heads, and the local CLI. No real market or broker access.
