//! SQLite-backed simulated-event journal. No broker or market-data access.
//! Always replay verified events before returning account state or appending.

use anyhow::{ensure, Context, Result};
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use sqlx::{
    sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous},
    pool::PoolConnection, Acquire, QueryBuilder, Row, Sqlite, SqlitePool, Transaction,
};
use std::{collections::BTreeSet, fs::{self, File, OpenOptions}, io::{Read, Write}, path::Path, time::Duration};

use super::paper_ledger::{AccountSnapshot, ApplyOutcome, JournalEvent, PaperConfig, PaperLedger};

pub mod partitioned;

const SCHEMA_VERSION: i64 = 1;
const PAPER_META_DDL: &str = r#"CREATE TABLE paper_meta (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                schema_version INTEGER NOT NULL,
                ledger_id TEXT NOT NULL,
                config_json TEXT NOT NULL,
                head_seq INTEGER NOT NULL CHECK(head_seq >= 0),
                head_hash TEXT NOT NULL CHECK(length(head_hash) = 64)
            )"#;
const PAPER_EVENTS_DDL: &str = r#"CREATE TABLE paper_events (
                seq INTEGER PRIMARY KEY CHECK(seq > 0),
                event_id TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB)) <= 4096),
                prev_hash TEXT NOT NULL CHECK(length(prev_hash) = 64),
                event_hash TEXT NOT NULL CHECK(length(event_hash) = 64)
            )"#;
/// This development store replays the entire journal for each operation.
pub const MAX_EVENTS: i64 = 196_608;
/// Maximum events in one atomic compare-and-append transaction.
pub const MAX_BATCH_EVENTS: usize = 128;
const MAX_PAYLOAD_BYTES: usize = 4096;
const BACKUP_VERSION: u32 = 1;
/// Bound the complete logical backup before parsing untrusted input.
pub const MAX_BACKUP_BYTES: usize = 65 * 1024 * 1024;
/// Bound each logical backup segment independently of the full journal size.
pub const SEGMENT_EVENTS: usize = 1024;
const MAX_SEGMENT_BYTES: usize = SEGMENT_EVENTS * (MAX_PAYLOAD_BYTES + 1) + 2;
const MAX_MANIFEST_BYTES: usize = 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct JournalHead {
    pub sequence: i64,
    pub hash: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerifiedState {
    pub head: JournalHead,
    pub account: AccountSnapshot,
}

/// Store independently of the database. Trust in this value is supplied by the
/// caller, not by the SHA-256 chain itself.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct JournalCheckpoint {
    pub ledger_id: String,
    pub head: JournalHead,
}

/// A duplicate confirms the exact history segment, not how it was originally committed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BatchReceipt {
    pub outcome: ApplyOutcome,
    pub batch_end: JournalCheckpoint,
    pub current_head: JournalCheckpoint,
}

#[derive(Debug, Clone)]
pub struct ExportedBackup {
    pub checkpoint: JournalCheckpoint,
    pub bytes: Vec<u8>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct BackupV1 {
    version: u32,
    ledger_id: String,
    config: PaperConfig,
    head: JournalHead,
    events: Vec<JournalEvent>,
}

/// Independent account configuration and exact trusted journal head.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct JournalTransferInput {
    pub config: PaperConfig,
    pub checkpoint: JournalCheckpoint,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SegmentedBackupReceipt {
    pub checkpoint: JournalCheckpoint,
    pub segments: usize,
    pub manifest_sha256: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SegmentDescriptor {
    first_sequence: i64,
    last_sequence: i64,
    previous_hash: String,
    last_hash: String,
    bytes: usize,
    sha256: String,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SegmentedManifest {
    version: u32,
    ledger_id: String,
    config: PaperConfig,
    head: JournalHead,
    segment_events: usize,
    segments: Vec<SegmentDescriptor>,
}

/// An explicitly identified, isolated, single-currency paper account. Separate
/// instances coordinate writes through SQLite; no in-memory state is authoritative.
pub struct PaperStore {
    pool: SqlitePool,
    ledger_id: String,
    config: PaperConfig,
    checkpoint_floor: Option<JournalCheckpoint>,
    read_only: bool,
}

/// Long-lived writer for an exclusively owned, trusted local SQLite file.
/// A dedicated connection retains the fully verified prefix in memory.
/// Every call checks that no OTHER SQLite connection committed a change.
/// Any failure or cancellation invalidates the handle; reopen and fully
/// audit instead of guessing whether a commit succeeded.
pub struct IncrementalPaperWriter {
    store: PaperStore,
    connection: PoolConnection<Sqlite>,
    ledger: PaperLedger,
    head: JournalHead,
    data_version: i64,
    poisoned: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IncrementalState {
    pub checkpoint: JournalCheckpoint,
    pub account: AccountSnapshot,
}

#[derive(Debug)]
struct EncodedAppend {
    sequence: i64,
    event_id: String,
    payload: String,
    previous_hash: String,
    hash: String,
}

impl PaperStore {
    /// Never opens or replaces a pre-existing file. If initialization fails,
    /// leave the file in place for inspection rather than silently resetting it.
    pub async fn create(path: &Path, ledger_id: &str, config: PaperConfig) -> Result<Self> {
        let ledger = PaperLedger::new(config)?;
        Self::create_from_ledger(path, ledger_id, ledger, None).await
    }

    async fn create_from_ledger(
        path: &Path,
        ledger_id: &str,
        ledger: PaperLedger,
        checkpoint_floor: Option<JournalCheckpoint>,
    ) -> Result<Self> {
        validate_identity(ledger_id, ledger.config())?;
        ensure!(
            ledger.journal().len() <= MAX_EVENTS as usize,
            "Paper journal capacity exceeded"
        );
        let (head, _) = replay_with_head(ledger.config(), ledger_id, ledger.journal(), checkpoint_floor.as_ref())?;
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .context("Paper ledger must be created at a new file path")?
            .sync_all()?;

        let mut store = Self::connect(path, ledger_id, ledger.config().clone()).await?;
        store.checkpoint_floor = checkpoint_floor;
        let config_json = encode(&store.config)?;
        let hash = genesis(&store.ledger_id, &config_json);
        let mut tx = store.pool.begin().await?;
        sqlx::query(
            PAPER_META_DDL,
        )
        .execute(&mut *tx)
        .await?;
        sqlx::query(
            PAPER_EVENTS_DDL,
        )
        .execute(&mut *tx)
        .await?;
        let mut previous_hash = hash;
        let mut sequence = 0i64;
        for chunk in ledger.journal().chunks(MAX_BATCH_EVENTS) {
            let mut encoded = Vec::with_capacity(chunk.len());
            for event in chunk {
                sequence = sequence.checked_add(1).context("Replay sequence overflow")?;
                let payload = encode(event)?;
                let next_hash = event_digest(sequence, &previous_hash, &payload);
                encoded.push((sequence, &event.event_id, payload, previous_hash, next_hash.clone()));
                previous_hash = next_hash;
            }
            let mut query = QueryBuilder::<Sqlite>::new(
                "INSERT INTO paper_events (seq,event_id,payload,prev_hash,event_hash) "
            );
            query.push_values(encoded.iter(), |mut row, (seq, id, payload, prev, next)| {
                row.push_bind(*seq).push_bind(id.as_str()).push_bind(payload.as_str())
                    .push_bind(prev.as_str()).push_bind(next.as_str());
            });
            let inserted = query.build().execute(&mut *tx).await?;
            ensure!(inserted.rows_affected() == chunk.len() as u64, "Restore insert count mismatch");
        }
        ensure!(sequence == head.sequence, "Unexpected restore sequence");
        ensure!(previous_hash == head.hash, "Unexpected restore head");
        sqlx::query("INSERT INTO paper_meta VALUES (1, ?, ?, ?, ?, ?)")
            .bind(SCHEMA_VERSION)
            .bind(&store.ledger_id)
            .bind(&config_json)
            .bind(head.sequence)
            .bind(&head.hash)
            .execute(&mut *tx)
            .await?;
        // Verify inside the same transaction so a failed initialization never
        // publishes a valid-looking, empty account in place of a restored one.
        let (restored, restored_head) = store.load(&mut tx).await?;
        ensure!(
            restored_head == head && restored.snapshot()? == ledger.snapshot()?,
            "Restored paper journal differs from verified input"
        );
        tx.commit().await?;
        Ok(store)
    }

    /// Persist a completed, deterministic replay in a new database. The
    /// complete event history is checked and published in one transaction.
    pub async fn persist_replay(path: &Path, ledger_id: &str, ledger: PaperLedger) -> Result<Self> {
        Self::create_from_ledger(path, ledger_id, ledger, None).await
    }

    /// Verify a previous output against a recomputed replay, not merely against
    /// its own internal hash chain. Refuse a different or incomplete history.
    pub async fn verify_replay(&self, expected: &PaperLedger) -> Result<VerifiedState> {
        ensure!(expected.config() == &self.config, "Replay configuration mismatch");
        let mut tx = self.pool.begin().await?;
        let (ledger, head) = self.load(&mut tx).await?;
        ensure!(ledger.journal() == expected.journal(), "Stored replay events differ");
        let account = ledger.snapshot()?;
        ensure!(account == expected.snapshot()?, "Stored replay account differs");
        tx.commit().await?;
        Ok(VerifiedState { head, account })
    }

    /// Verify that every committed event is the exact prefix of a recomputed
    /// experiment. This does not authorize arbitrary new events. A caller can
    /// use the returned head for a subsequent compare-and-append transaction.
    pub async fn verify_replay_prefix(&self, expected: &PaperLedger) -> Result<VerifiedState> {
        ensure!(expected.config() == &self.config, "Replay configuration mismatch");
        let mut tx = self.pool.begin().await?;
        let (ledger, head) = self.load(&mut tx).await?;
        ensure!(
            expected.journal().get(..ledger.journal().len()) == Some(ledger.journal()),
            "Stored history is not the expected replay prefix"
        );
        let account = ledger.snapshot()?;
        tx.commit().await?;
        Ok(VerifiedState { head, account })
    }

    /// Requires an existing file, exact original account ID and configuration.
    /// Missing, corrupt and unsupported databases fail closed; no auto-migration.
    pub async fn open(path: &Path, ledger_id: &str, config: PaperConfig) -> Result<Self> {
        validate_identity(ledger_id, &config)?;
        let store = Self::connect(path, ledger_id, config).await?;
        store.audit().await?;
        Ok(store)
    }

    /// A trusted checkpoint is a lower bound on the accepted history, not an
    /// equality check. Later valid descendants may continue trading in paper mode.
    /// Every subsequent audit, export and append checks this floor in its own
    /// transaction. The caller must supply the latest independently retained
    /// checkpoint when restarting the process.
    pub async fn open_with_checkpoint(
        path: &Path,
        ledger_id: &str,
        config: PaperConfig,
        checkpoint: JournalCheckpoint,
    ) -> Result<Self> {
        validate_identity(ledger_id, &config)?;
        validate_checkpoint(ledger_id, &checkpoint)?;
        let mut store = Self::connect(path, ledger_id, config).await?;
        store.checkpoint_floor = Some(checkpoint);
        store.audit().await?;
        Ok(store)
    }

    /// Produce an internally consistent logical backup without copying SQLite
    /// files or depending on WAL checkpoint timing. Persist the returned
    /// checkpoint independently if rollback detection is required.
    pub async fn export_backup(&self) -> Result<ExportedBackup> {
        let mut tx = self.pool.begin().await?;
        let (ledger, head) = self.load(&mut tx).await?;
        let backup = BackupV1 {
            version: BACKUP_VERSION,
            ledger_id: self.ledger_id.clone(),
            config: self.config.clone(),
            head: head.clone(),
            events: ledger.journal().to_vec(),
        };
        let bytes = serde_json::to_vec(&backup)?;
        ensure!(bytes.len() <= MAX_BACKUP_BYTES, "Paper backup too large");
        tx.commit().await?;
        Ok(ExportedBackup {
            checkpoint: JournalCheckpoint { ledger_id: self.ledger_id.clone(), head },
            bytes,
        })
    }

    /// Restore ONLY into a new file. The supplied checkpoint must match the
    /// exact backup head; a prefix or checkpoint read only from this untrusted
    /// backup is not independent evidence. Validate before touching the path.
    /// All events and metadata are created in a single SQLite transaction.
    pub async fn restore_backup(
        path: &Path,
        ledger_id: &str,
        config: PaperConfig,
        bytes: &[u8],
        expected: JournalCheckpoint,
    ) -> Result<Self> {
        validate_identity(ledger_id, &config)?;
        validate_checkpoint(ledger_id, &expected)?;
        ensure!(bytes.len() <= MAX_BACKUP_BYTES, "Paper backup too large");
        let backup: BackupV1 = serde_json::from_slice(bytes)?;
        ensure!(backup.version == BACKUP_VERSION, "Unsupported paper backup version");
        ensure!(
            backup.ledger_id == ledger_id && backup.config == config,
            "Paper backup account or configuration mismatch"
        );
        // Reject silently ignored fields, alternative encodings and trailing bytes.
        ensure!(serde_json::to_vec(&backup)? == bytes, "Noncanonical paper backup");
        ensure!(backup.head == expected.head, "Paper backup checkpoint mismatch");
        let (head, ledger) = replay_with_head(&config, ledger_id, &backup.events, Some(&expected))?;
        ensure!(head == expected.head, "Paper backup replay head mismatch");
        Self::create_from_ledger(path, ledger_id, ledger, Some(expected)).await
    }


    /// Export a consistent, fully audited logical backup into a NEW directory.
    /// Require an exact externally retained head; no old directory is modified.
    /// Each segment is bounded and fsynced; the manifest is published last.
    pub async fn export_segmented_backup(
        &self, directory: &Path, expected: &JournalCheckpoint,
    ) -> Result<SegmentedBackupReceipt> {
        validate_checkpoint(&self.ledger_id, expected)?;
        let mut tx = self.pool.begin().await?;
        let (ledger, head) = self.load(&mut tx).await?;
        ensure!(head == expected.head, "Segmented export checkpoint mismatch");
        tx.commit().await?;

        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(directory).context("Segmented backup requires a new directory")?;

        let mut sequence = 0i64;
        let mut hash = genesis(&self.ledger_id, &encode(&self.config)?);
        let mut segments = Vec::new();
        for (index, events) in ledger.journal().chunks(SEGMENT_EVENTS).enumerate() {
            let first_sequence = sequence + 1;
            let previous_hash = hash.clone();
            for event in events {
                sequence += 1;
                hash = event_digest(sequence, &hash, &encode(event)?);
            }
            let bytes = serde_json::to_vec(events)?;
            ensure!(bytes.len() <= MAX_SEGMENT_BYTES, "Segmented backup payload too large");
            write_new(&directory.join(segment_name(index)), &bytes)?;
            segments.push(SegmentDescriptor {
                first_sequence, last_sequence: sequence, previous_hash, last_hash: hash.clone(),
                bytes: bytes.len(), sha256: hex::encode(Sha256::digest(&bytes)),
            });
        }
        ensure!(sequence == head.sequence && hash == head.hash, "Segmented backup head mismatch");
        let manifest = SegmentedManifest {
            version: 1, ledger_id: self.ledger_id.clone(), config: self.config.clone(),
            head, segment_events: SEGMENT_EVENTS, segments,
        };
        let bytes = serde_json::to_vec(&manifest)?;
        ensure!(bytes.len() <= MAX_MANIFEST_BYTES, "Segmented manifest too large");
        write_new(&directory.join("manifest.json"), &bytes)?;
        sync_directory(directory)?;
        if let Some(parent) = directory.parent() {
            let parent = if parent.as_os_str().is_empty() { Path::new(".") } else { parent };
            sync_directory(parent)?;
        }
        let receipt = SegmentedBackupReceipt {
            checkpoint: expected.clone(), segments: manifest.segments.len(),
            manifest_sha256: hex::encode(Sha256::digest(&bytes)),
        };
        // Independent readback of the exact files and economic history.
        ensure!(Self::verify_segmented_backup(directory, &self.config, expected)? == receipt,
            "Segmented backup readback mismatch");
        Ok(receipt)
    }

    /// Offline validation only. The final hash and account config must come
    /// from trusted independent evidence, not the untrusted backup itself.
    pub fn verify_segmented_backup(
        directory: &Path, config: &PaperConfig, expected: &JournalCheckpoint,
    ) -> Result<SegmentedBackupReceipt> {
        Ok(read_segmented(directory, config, expected)?.1)
    }

    /// Restore to a NEW SQLite database only after all segments have passed
    /// economic replay and exact trusted head verification. Existing accounts
    /// are never overwritten or automatically activated.
    pub async fn restore_segmented_backup(
        path: &Path, directory: &Path, config: &PaperConfig, expected: &JournalCheckpoint,
    ) -> Result<(Self, SegmentedBackupReceipt)> {
        let (ledger, receipt) = read_segmented(directory, config, expected)?;
        let store = Self::create_from_ledger(path, &expected.ledger_id, ledger, Some(expected.clone())).await?;
        Ok((store, receipt))
    }

    /// Read-only SQLite connection; no writable fallback or journal-mode change.
    /// WAL readers may still require SQLite's auxiliary SHM/WAL files.
    pub async fn open_read_only(path: &Path, ledger_id: &str, config: PaperConfig) -> Result<Self> {
        validate_identity(ledger_id, &config)?;
        let store = Self::connect_mode(path, ledger_id, config, true).await?;
        store.audit().await?;
        Ok(store)
    }

    /// Open read-only with an independently supplied trusted history floor.
    pub async fn open_read_only_with_checkpoint(
        path: &Path, ledger_id: &str, config: PaperConfig, checkpoint: JournalCheckpoint,
    ) -> Result<Self> {
        validate_identity(ledger_id, &config)?;
        validate_checkpoint(ledger_id, &checkpoint)?;
        let mut store = Self::connect_mode(path, ledger_id, config, true).await?;
        store.checkpoint_floor = Some(checkpoint);
        store.audit().await?;
        Ok(store)
    }

    async fn connect(path: &Path, ledger_id: &str, config: PaperConfig) -> Result<Self> {
        Self::connect_mode(path, ledger_id, config, false).await
    }

    async fn connect_mode(path: &Path, ledger_id: &str, config: PaperConfig, read_only: bool) -> Result<Self> {
        ensure!(
            std::fs::symlink_metadata(path)?.file_type().is_file(),
            "Paper ledger requires a regular file (not a symlink)"
        );
        let options = SqliteConnectOptions::new()
            .filename(path)
            .create_if_missing(false)
            .read_only(read_only)
            .busy_timeout(Duration::from_secs(5));
        let options = if read_only {
            options.pragma("query_only", "ON")
        } else {
            options.journal_mode(SqliteJournalMode::Wal).synchronous(SqliteSynchronous::Full)
        };
        let pool = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_with(options)
            .await?;
        Ok(Self {
            pool,
            ledger_id: ledger_id.to_owned(),
            config,
            checkpoint_floor: None,
            read_only,
        })
    }

    /// Switch a normal v1 store to a connection-pinned incremental writer.
    /// No disk snapshot is trusted: schema and the entire journal are checked
    /// again on this exact connection before reusing any economic state.
    /// This mode rejects extra tables, indexes, views and triggers.
    pub async fn into_incremental(self) -> Result<IncrementalPaperWriter> {
        ensure!(!self.read_only, "Read-only paper store refuses incremental writer");
        let mut connection = self.pool.acquire().await?;
        let mut tx = connection.begin().await?;
        let before = data_version(&mut tx).await?;
        check_incremental_schema(&mut tx).await?;
        let (ledger, head) = self.load(&mut tx).await?;
        ensure!(data_version(&mut tx).await? == before, "External SQLite change during initial audit");
        tx.commit().await?;
        Ok(IncrementalPaperWriter {
            store: self, connection, ledger, head, data_version: before, poisoned: false,
        })
    }

    pub async fn close(self) {
        self.pool.close().await;
    }

    /// A consistent read transaction checks every accepted event and the stored
    /// journal head before exposing a derived snapshot.
    pub async fn audit(&self) -> Result<VerifiedState> {
        let mut tx = self.pool.begin().await?;
        let (ledger, head) = self.load(&mut tx).await?;
        let account = ledger.snapshot()?;
        tx.commit().await?;
        Ok(VerifiedState { head, account })
    }

    /// The latest verified head may be retained by an independent system.
    pub async fn checkpoint(&self) -> Result<JournalCheckpoint> {
        let state = self.audit().await?;
        Ok(JournalCheckpoint { ledger_id: self.ledger_id.clone(), head: state.head })
    }

    /// Acquire SQLite's writer lock *before* reading any state. Never append
    /// from a cached snapshot. Commit the event and journal head atomically.
    /// A failed/ambiguous commit can safely be retried using the same event ID.
    pub async fn apply(&self, event: JournalEvent) -> Result<ApplyOutcome> {
        ensure!(!self.read_only, "Read-only paper store refuses writes");
        let mut tx = self.pool.begin().await?;
        let locked = sqlx::query("UPDATE paper_meta SET head_seq = head_seq WHERE id = 1")
            .execute(&mut *tx)
            .await?;
        ensure!(locked.rows_affected() == 1, "Missing paper ledger metadata");

        let (mut ledger, previous) = self.load(&mut tx).await?;
        let outcome = ledger.apply(event.clone())?;
        if outcome == ApplyOutcome::Duplicate {
            tx.rollback().await?;
            return Ok(outcome);
        }
        ensure!(previous.sequence < MAX_EVENTS, "Paper journal capacity reached");
        let next_sequence = previous.sequence + 1;
        let payload = encode(&event)?;
        let next_hash = event_digest(next_sequence, &previous.hash, &payload);

        sqlx::query(
            "INSERT INTO paper_events (seq, event_id, payload, prev_hash, event_hash) VALUES (?, ?, ?, ?, ?)",
        )
        .bind(next_sequence)
        .bind(&event.event_id)
        .bind(&payload)
        .bind(&previous.hash)
        .bind(&next_hash)
        .execute(&mut *tx)
        .await?;

        let updated = sqlx::query(
            "UPDATE paper_meta SET head_seq = ?, head_hash = ? WHERE id = 1 AND head_seq = ? AND head_hash = ?",
        )
        .bind(next_sequence)
        .bind(&next_hash)
        .bind(previous.sequence)
        .bind(&previous.hash)
        .execute(&mut *tx)
        .await?;
        ensure!(updated.rows_affected() == 1, "Paper journal head changed");
        tx.commit().await?;
        Ok(outcome)
    }

    /// Append a bounded sequence against an exact expected head. Replay the
    /// verified journal once per batch. A stale head cannot append new events.
    /// Retry an ambiguous commit with the ORIGINAL checkpoint and ordered
    /// events: the exact stored segment is a no-op, even after further appends.
    pub async fn apply_batch(
        &self,
        expected: &JournalCheckpoint,
        events: &[JournalEvent],
    ) -> Result<BatchReceipt> {
        ensure!(!self.read_only, "Read-only paper store refuses writes");
        validate_checkpoint(&self.ledger_id, expected)?;
        ensure!((1..=MAX_BATCH_EVENTS).contains(&events.len()), "Invalid paper batch size");
        let end_sequence = expected.head.sequence.checked_add(i64::try_from(events.len())?)
            .context("Paper batch sequence overflow")?;
        ensure!(end_sequence <= MAX_EVENTS, "Paper journal capacity reached");
        let mut ids = BTreeSet::new();
        let mut encoded = Vec::with_capacity(events.len());
        let mut hash = expected.head.hash.clone();
        for (index, event) in events.iter().enumerate() {
            ensure!(ids.insert(event.event_id.as_str()), "Duplicate ID inside paper batch");
            let payload = encode(event)?;
            let sequence = expected.head.sequence + i64::try_from(index)? + 1;
            let next_hash = event_digest(sequence, &hash, &payload);
            encoded.push((sequence, payload, hash, next_hash.clone()));
            hash = next_hash;
        }
        let batch_end = JournalCheckpoint {
            ledger_id: self.ledger_id.clone(),
            head: JournalHead { sequence: end_sequence, hash },
        };

        let mut tx = self.pool.begin().await?;
        let locked = sqlx::query("UPDATE paper_meta SET head_seq = head_seq WHERE id = 1")
            .execute(&mut *tx).await?;
        ensure!(locked.rows_affected() == 1, "Missing paper ledger metadata");
        let (mut ledger, previous) = self.load(&mut tx).await?;
        ensure!(previous.sequence >= expected.head.sequence, "Paper batch checkpoint is ahead of journal");
        let prefix_hash = if expected.head.sequence == 0 {
            genesis(&self.ledger_id, &encode(&self.config)?)
        } else {
            sqlx::query_scalar::<_, String>("SELECT event_hash FROM paper_events WHERE seq = ?")
                .bind(expected.head.sequence).fetch_one(&mut *tx).await?
        };
        ensure!(prefix_hash == expected.head.hash, "Paper batch checkpoint diverges");
        if previous.sequence != expected.head.sequence {
            let start = usize::try_from(expected.head.sequence)?;
            let end = usize::try_from(end_sequence)?;
            ensure!(
                ledger.journal().get(start..end) == Some(events),
                "Stale paper batch checkpoint or conflicting committed segment"
            );
            tx.rollback().await?;
            return Ok(BatchReceipt {
                outcome: ApplyOutcome::Duplicate,
                batch_end,
                current_head: JournalCheckpoint { ledger_id: self.ledger_id.clone(), head: previous },
            });
        }

        // Validate every event and resulting state before inserting any row.
        for event in events {
            ensure!(
                ledger.apply(event.clone())? == ApplyOutcome::Applied,
                "Paper batch contains a previously accepted event"
            );
        }
        for (event, (sequence, payload, prev_hash, next_hash)) in events.iter().zip(&encoded) {
            sqlx::query(
                "INSERT INTO paper_events (seq, event_id, payload, prev_hash, event_hash) VALUES (?, ?, ?, ?, ?)",
            )
            .bind(*sequence).bind(&event.event_id).bind(payload).bind(prev_hash).bind(next_hash)
            .execute(&mut *tx).await?;
        }
        let updated = sqlx::query(
            "UPDATE paper_meta SET head_seq = ?, head_hash = ? WHERE id = 1 AND head_seq = ? AND head_hash = ?",
        )
        .bind(batch_end.head.sequence).bind(&batch_end.head.hash)
        .bind(previous.sequence).bind(&previous.hash).execute(&mut *tx).await?;
        ensure!(updated.rows_affected() == 1, "Paper journal head changed");
        tx.commit().await?;
        Ok(BatchReceipt {
            outcome: ApplyOutcome::Applied,
            current_head: batch_end.clone(),
            batch_end,
        })
    }

    /// Extend one deterministic replay using a precomputed, validated ledger.
    /// Verify the exact current history under the writer lock and append the
    /// entire missing suffix in ONE transaction. Internal forward engine only.
    /// The caller supplies the earlier verified head and complete expected
    /// ledger, including all original bar seals. Never trust a cached balance.
    pub(crate) async fn extend_verified_replay(
        &self,
        checkpoint: &JournalCheckpoint,
        expected: &PaperLedger,
    ) -> Result<VerifiedState> {
        ensure!(!self.read_only, "Read-only paper store refuses writes");
        validate_checkpoint(&self.ledger_id, checkpoint)?;
        ensure!(expected.config() == &self.config, "Replay configuration mismatch");
        ensure!(expected.journal().len() <= MAX_EVENTS as usize, "Paper journal capacity exceeded");
        let mut tx = self.pool.begin().await?;
        let locked = sqlx::query("UPDATE paper_meta SET head_seq = head_seq WHERE id = 1")
            .execute(&mut *tx).await?;
        ensure!(locked.rows_affected() == 1, "Missing paper ledger metadata");
        let (ledger, previous) = self.load(&mut tx).await?;
        ensure!(previous == checkpoint.head, "Replay head changed since preflight");
        let count = ledger.journal().len();
        ensure!(
            expected.journal().get(..count) == Some(ledger.journal()),
            "Stored history is not the expected replay prefix"
        );
        let suffix = &expected.journal()[count..];
        let account = expected.snapshot()?;
        if suffix.is_empty() {
            ensure!(ledger.snapshot()? == account, "Stored replay account differs");
            tx.rollback().await?;
            return Ok(VerifiedState { head: previous, account });
        }

        let mut sequence = previous.sequence;
        let mut hash = previous.hash.clone();
        // Keep each SQL statement below SQLite's conservative 999-bind limit.
        // All statements and the final head update share the same transaction.
        for chunk in suffix.chunks(MAX_BATCH_EVENTS) {
            let mut encoded = Vec::with_capacity(chunk.len());
            for event in chunk {
                sequence = sequence.checked_add(1).context("Replay sequence overflow")?;
                let payload = encode(event)?;
                let next_hash = event_digest(sequence, &hash, &payload);
                encoded.push((sequence, &event.event_id, payload, hash, next_hash.clone()));
                hash = next_hash;
            }
            let mut query = QueryBuilder::<Sqlite>::new(
                "INSERT INTO paper_events (seq, event_id, payload, prev_hash, event_hash) "
            );
            query.push_values(encoded.iter(), |mut row, (seq, id, payload, prev, next)| {
                row.push_bind(*seq).push_bind(id.as_str()).push_bind(payload.as_str())
                    .push_bind(prev.as_str()).push_bind(next.as_str());
            });
            query.build().execute(&mut *tx).await?;
        }
        ensure!(sequence == i64::try_from(expected.journal().len())?, "Unexpected replay length");
        let updated = sqlx::query(
            "UPDATE paper_meta SET head_seq = ?, head_hash = ? WHERE id = 1 AND head_seq = ? AND head_hash = ?",
        )
        .bind(sequence).bind(&hash).bind(previous.sequence).bind(&previous.hash)
        .execute(&mut *tx).await?;
        ensure!(updated.rows_affected() == 1, "Paper journal head changed");
        // Verify the written rows and economics BEFORE committing, including
        // unexpected database triggers or a conflicting history.
        let (written, head) = self.load(&mut tx).await?;
        ensure!(
            head.sequence == sequence && head.hash == hash
                && written.journal() == expected.journal()
                && written.snapshot()? == account,
            "Written replay differs from independently computed history"
        );
        tx.commit().await?;
        Ok(VerifiedState { head, account })
    }

    async fn load(&self, tx: &mut Transaction<'_, Sqlite>) -> Result<(PaperLedger, JournalHead)> {
        let metadata = sqlx::query(
            r#"SELECT id, schema_version, ledger_id,
                CASE WHEN length(CAST(config_json AS BLOB)) <= 4096 THEN config_json END AS config_json,
                head_seq, head_hash
                FROM paper_meta LIMIT 2"#,
        )
        .fetch_all(&mut **tx)
        .await?;
        ensure!(metadata.len() == 1, "Invalid paper ledger metadata count");
        let meta = &metadata[0];
        ensure!(
            meta.try_get::<i64, _>("id")? == 1
                && meta.try_get::<i64, _>("schema_version")? == SCHEMA_VERSION,
            "Unsupported paper ledger schema"
        );
        ensure!(
            meta.try_get::<String, _>("ledger_id")? == self.ledger_id,
            "Paper ledger identity mismatch"
        );
        let config_json = encode(&self.config)?;
        ensure!(
            meta.try_get::<Option<String>, _>("config_json")?.as_deref()
                == Some(config_json.as_str()),
            "Paper ledger configuration mismatch"
        );
        let head = JournalHead {
            sequence: meta.try_get("head_seq")?,
            hash: meta.try_get("head_hash")?,
        };
        ensure!(
            (0..=MAX_EVENTS).contains(&head.sequence),
            "Invalid paper journal head sequence"
        );

        let mut previous_hash = genesis(&self.ledger_id, &config_json);
        let mut checkpoint_matched = false;
        if let Some(checkpoint) = &self.checkpoint_floor {
            ensure!(head.sequence >= checkpoint.head.sequence, "Paper journal rolled back");
            checkpoint_matched = check_prefix(checkpoint, 0, &previous_hash)?;
        }
        let mut ledger = PaperLedger::new(self.config.clone())?;
        // Stream rows rather than materializing the full SQL result. The
        // verified ledger still retains its accepted events for exact retries.
        let mut rows = sqlx::query(
            r#"SELECT seq, event_id,
                CASE WHEN length(CAST(payload AS BLOB)) <= 4096 THEN payload END AS payload,
                prev_hash, event_hash
                FROM paper_events ORDER BY seq LIMIT ?"#,
        )
        .bind(MAX_EVENTS + 1)
        .fetch(&mut **tx);
        let mut sequence = 0i64;
        while let Some(row) = rows.try_next().await? {
            sequence += 1;
            ensure!(sequence <= head.sequence, "Paper journal length differs from committed head");
            ensure!(
                row.try_get::<i64, _>("seq")? == sequence,
                "Paper journal sequence gap"
            );
            let payload: String = row
                .try_get::<Option<String>, _>("payload")?
                .context("Missing or oversized paper event")?;
            let event: JournalEvent = serde_json::from_str(&payload)?;
            ensure!(
                encode(&event)? == payload
                    && row.try_get::<String, _>("event_id")? == event.event_id,
                "Noncanonical or mismatched paper event"
            );
            let expected_hash = event_digest(sequence, &previous_hash, &payload);
            ensure!(
                row.try_get::<String, _>("prev_hash")? == previous_hash
                    && row.try_get::<String, _>("event_hash")? == expected_hash,
                "Paper event digest mismatch"
            );
            ensure!(
                ledger.apply(event)? == ApplyOutcome::Applied,
                "Duplicate accepted paper event"
            );
            previous_hash = expected_hash;
            if let Some(checkpoint) = &self.checkpoint_floor {
                checkpoint_matched |= check_prefix(checkpoint, sequence, &previous_hash)?;
            }
        }
        ensure!(sequence == head.sequence, "Paper journal length differs from committed head");
        ensure!(
            self.checkpoint_floor.is_none() || checkpoint_matched,
            "Trusted paper checkpoint not found"
        );
        ensure!(previous_hash == head.hash, "Paper journal head digest mismatch");
        Ok((ledger, head))
    }
}


fn normalized_sql(sql: &str) -> String {
    sql.split_whitespace().collect::<Vec<_>>().join(" ")
}

async fn data_version(tx: &mut Transaction<'_, Sqlite>) -> Result<i64> {
    Ok(sqlx::query_scalar("PRAGMA main.data_version").fetch_one(&mut **tx).await?)
}

async fn check_incremental_schema(tx: &mut Transaction<'_, Sqlite>) -> Result<()> {
    let mode: String = sqlx::query_scalar("PRAGMA main.journal_mode").fetch_one(&mut **tx).await?;
    let sync: i64 = sqlx::query_scalar("PRAGMA main.synchronous").fetch_one(&mut **tx).await?;
    ensure!(mode.eq_ignore_ascii_case("wal") && sync >= 2, "Incremental writer requires WAL/FULL");
    let rows = sqlx::query("SELECT type, name, tbl_name, sql FROM main.sqlite_schema ORDER BY name LIMIT 4")
        .fetch_all(&mut **tx).await?;
    ensure!(rows.len() == 3, "Unexpected incremental paper schema object");
    for row in rows {
        let kind: String = row.try_get("type")?;
        let name: String = row.try_get("name")?;
        let table: String = row.try_get("tbl_name")?;
        let sql: Option<String> = row.try_get("sql")?;
        match name.as_str() {
            "paper_meta" if kind == "table" && table == name => {
                ensure!(sql.as_deref().map(normalized_sql) == Some(normalized_sql(PAPER_META_DDL)),
                    "Unexpected paper metadata schema");
            }
            "paper_events" if kind == "table" && table == name => {
                ensure!(sql.as_deref().map(normalized_sql) == Some(normalized_sql(PAPER_EVENTS_DDL)),
                    "Unexpected paper event schema");
            }
            "sqlite_autoindex_paper_events_1" if kind == "index" && table == "paper_events" => {
                ensure!(sql.is_none(), "Unexpected paper index definition");
            }
            _ => anyhow::bail!("Unexpected incremental paper schema object"),
        }
    }
    let integrity: String = sqlx::query_scalar("PRAGMA main.integrity_check(1)")
        .fetch_one(&mut **tx).await?;
    ensure!(integrity == "ok", "Paper SQLite integrity check failed");
    Ok(())
}

async fn check_cached_head(
    tx: &mut Transaction<'_, Sqlite>, store: &PaperStore, head: &JournalHead, version: i64,
) -> Result<()> {
    ensure!(data_version(tx).await? == version, "External SQLite commit; reopen and audit");
    // Establish the read snapshot before attempting to upgrade it to a writer.
    // In WAL mode a competing commit after this read prevents a stale upgrade.
    let row = sqlx::query(
        "SELECT schema_version, ledger_id, config_json, head_seq, head_hash FROM paper_meta WHERE id=1"
    ).fetch_one(&mut **tx).await?;
    ensure!(
        row.try_get::<i64, _>("schema_version")? == SCHEMA_VERSION
            && row.try_get::<String, _>("ledger_id")? == store.ledger_id
            && row.try_get::<String, _>("config_json")? == encode(&store.config)?
            && row.try_get::<i64, _>("head_seq")? == head.sequence
            && row.try_get::<String, _>("head_hash")? == head.hash,
        "Incremental paper head or identity changed"
    );
    ensure!(data_version(tx).await? == version, "External SQLite commit; reopen and audit");
    Ok(())
}

impl IncrementalPaperWriter {
    /// The cache is valid only on this connection while no external SQLite
    /// writer changes the file. This is not an independent full replay.
    pub async fn checked_state(&mut self) -> Result<IncrementalState> {
        ensure!(!self.poisoned, "Incremental writer invalidated; reopen and audit");
        self.poisoned = true;
        let mut tx = self.connection.begin().await?;
        check_cached_head(&mut tx, &self.store, &self.head, self.data_version).await?;
        let account = self.ledger.snapshot()?;
        tx.commit().await?;
        self.poisoned = false;
        Ok(IncrementalState {
            checkpoint: JournalCheckpoint { ledger_id: self.store.ledger_id.clone(), head: self.head.clone() },
            account,
        })
    }

    /// Append only the new verified events, retaining the original economic
    /// transition semantics and journal format. The complete bounded suffix
    /// commits atomically per account; SQL statements use <=128 rows.
    /// Exact retries of a previously accepted segment remain no-ops.
    pub async fn append(
        &mut self, expected: &JournalCheckpoint, events: &[JournalEvent],
    ) -> Result<BatchReceipt> {
        ensure!(!self.poisoned, "Incremental writer invalidated; reopen and audit");
        self.poisoned = true;
        let receipt = self.append_inner(expected, events).await?;
        self.poisoned = false;
        Ok(receipt)
    }

    async fn append_inner(
        &mut self, expected: &JournalCheckpoint, events: &[JournalEvent],
    ) -> Result<BatchReceipt> {
        validate_checkpoint(&self.store.ledger_id, expected)?;
        ensure!(!events.is_empty() && events.len() <= MAX_EVENTS as usize, "Invalid incremental suffix size");
        let end = expected.head.sequence.checked_add(i64::try_from(events.len())?)
            .context("Incremental sequence overflow")?;
        ensure!(end <= MAX_EVENTS, "Paper journal capacity reached");
        ensure!(expected.head.sequence <= self.head.sequence, "Incremental checkpoint ahead of journal");
        let mut tx = self.connection.begin().await?;
        check_cached_head(&mut tx, &self.store, &self.head, self.data_version).await?;

        let prefix_hash = if expected.head.sequence == 0 {
            genesis(&self.store.ledger_id, &encode(&self.store.config)?)
        } else {
            sqlx::query_scalar::<_, String>("SELECT event_hash FROM paper_events WHERE seq=?")
                .bind(expected.head.sequence).fetch_one(&mut *tx).await?
        };
        ensure!(prefix_hash == expected.head.hash, "Incremental checkpoint diverges");

        let mut hash = prefix_hash;
        let mut encoded = Vec::with_capacity(events.len());
        for (index, event) in events.iter().enumerate() {
            let sequence = expected.head.sequence + i64::try_from(index)? + 1;
            let payload = encode(event)?;
            let next = event_digest(sequence, &hash, &payload);
            encoded.push(EncodedAppend {
                sequence, event_id: event.event_id.clone(), payload,
                previous_hash: hash, hash: next.clone(),
            });
            hash = next;
        }
        let batch_end = JournalCheckpoint {
            ledger_id: self.store.ledger_id.clone(), head: JournalHead { sequence: end, hash },
        };
        if expected.head.sequence != self.head.sequence {
            let start = usize::try_from(expected.head.sequence)?;
            ensure!(self.ledger.journal().get(start..usize::try_from(end)?) == Some(events),
                "Stale incremental checkpoint or partial/conflicting retry");
            tx.rollback().await?;
            return Ok(BatchReceipt {
                outcome: ApplyOutcome::Duplicate, batch_end,
                current_head: JournalCheckpoint {
                    ledger_id: self.store.ledger_id.clone(), head: self.head.clone(),
                },
            });
        }

        let staged = self.ledger.prepare_append(events)?;
        // Upgrade the *same read snapshot*. A concurrent SQLite commit must
        // either change data_version or make this WAL upgrade fail.
        let locked = sqlx::query("UPDATE paper_meta SET head_seq=head_seq WHERE id=1")
            .execute(&mut *tx).await?;
        ensure!(locked.rows_affected() == 1, "Missing paper metadata");
        ensure!(data_version(&mut tx).await? == self.data_version, "External SQLite commit; reopen and audit");

        for chunk in encoded.chunks(MAX_BATCH_EVENTS) {
            let mut query = QueryBuilder::<Sqlite>::new(
                "INSERT INTO paper_events (seq,event_id,payload,prev_hash,event_hash) "
            );
            query.push_values(chunk, |mut row, item| {
                row.push_bind(item.sequence).push_bind(item.event_id.as_str())
                    .push_bind(item.payload.as_str()).push_bind(item.previous_hash.as_str())
                    .push_bind(item.hash.as_str());
            });
            let inserted = query.build().execute(&mut *tx).await?;
            ensure!(inserted.rows_affected() == chunk.len() as u64, "Incremental insert count mismatch");
        }
        let updated = sqlx::query(
            "UPDATE paper_meta SET head_seq=?,head_hash=? WHERE id=1 AND head_seq=? AND head_hash=?"
        ).bind(end).bind(&batch_end.head.hash).bind(self.head.sequence).bind(&self.head.hash)
            .execute(&mut *tx).await?;
        ensure!(updated.rows_affected() == 1, "Incremental paper head changed");
        // Read back the exact inserted suffix (not the previously audited rows).
        {
            let mut rows = sqlx::query(
                "SELECT seq,event_id,payload,prev_hash,event_hash FROM paper_events WHERE seq>? ORDER BY seq LIMIT ?"
            ).bind(self.head.sequence).bind(i64::try_from(encoded.len())? + 1).fetch(&mut *tx);
            for item in &encoded {
                let row = rows.try_next().await?.context("Missing incremental event")?;
                ensure!(
                    row.try_get::<i64, _>("seq")? == item.sequence
                        && row.try_get::<String, _>("event_id")? == item.event_id
                        && row.try_get::<String, _>("payload")? == item.payload
                        && row.try_get::<String, _>("prev_hash")? == item.previous_hash
                        && row.try_get::<String, _>("event_hash")? == item.hash,
                    "Incremental event readback mismatch"
                );
            }
            ensure!(rows.try_next().await?.is_none(), "Unexpected incremental tail");
        }
        check_cached_head(&mut tx, &self.store, &batch_end.head, self.data_version).await?;
        tx.commit().await?;
        // No await between confirmed commit and updating the private cache.
        self.ledger.commit_append(staged);
        self.head = batch_end.head.clone();
        Ok(BatchReceipt {
            outcome: ApplyOutcome::Applied, current_head: batch_end.clone(), batch_end,
        })
    }

    pub async fn close(self) {
        let Self { store, connection, .. } = self;
        drop(connection);
        store.close().await;
    }
}


fn segment_name(index: usize) -> String {
    format!("segment-{:06}.json", index + 1)
}

fn write_new(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    Ok(())
}

fn sync_directory(path: &Path) -> Result<()> {
    #[cfg(unix)]
    File::open(path)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

fn read_bounded_file(path: &Path, max_bytes: usize) -> Result<Vec<u8>> {
    ensure!(fs::symlink_metadata(path)?.file_type().is_file(), "Backup member is not a regular file");
    let mut bytes = Vec::new();
    File::open(path)?.take(max_bytes as u64 + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= max_bytes, "Oversized backup member");
    Ok(bytes)
}

pub fn read_journal_transfer_input(path: &Path) -> Result<JournalTransferInput> {
    let bytes = read_bounded_file(path, 16 * 1024)?;
    let input: JournalTransferInput = serde_json::from_slice(&bytes)?;
    validate_identity(&input.checkpoint.ledger_id, &input.config)?;
    validate_checkpoint(&input.checkpoint.ledger_id, &input.checkpoint)?;
    Ok(input)
}

fn read_segmented(
    directory: &Path, config: &PaperConfig, expected: &JournalCheckpoint,
) -> Result<(PaperLedger, SegmentedBackupReceipt)> {
    validate_identity(&expected.ledger_id, config)?;
    validate_checkpoint(&expected.ledger_id, expected)?;
    ensure!(fs::symlink_metadata(directory)?.file_type().is_dir(), "Backup requires a real directory");
    let bytes = read_bounded_file(&directory.join("manifest.json"), MAX_MANIFEST_BYTES)?;
    let manifest: SegmentedManifest = serde_json::from_slice(&bytes)?;
    ensure!(serde_json::to_vec(&manifest)? == bytes, "Noncanonical segmented manifest");
    ensure!(manifest.version == 1 && manifest.segment_events == SEGMENT_EVENTS,
        "Unsupported segmented backup version");
    ensure!(manifest.ledger_id == expected.ledger_id && &manifest.config == config
        && manifest.head == expected.head, "Segmented backup identity or checkpoint mismatch");

    let total = usize::try_from(expected.head.sequence)?;
    let count = total.div_ceil(SEGMENT_EVENTS);
    ensure!(manifest.segments.len() == count, "Unexpected backup segment count");
    let mut names = BTreeSet::from(["manifest.json".to_owned()]);
    for index in 0..count { names.insert(segment_name(index)); }
    // Reject missing and unexpected members, without trusting any path from JSON.
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let name = entry.file_name().into_string().map_err(|_| anyhow::anyhow!("Invalid backup filename"))?;
        ensure!(names.remove(&name) && entry.file_type()?.is_file(), "Unexpected backup member");
    }
    ensure!(names.is_empty(), "Missing segmented backup member");

    let mut ledger = PaperLedger::new(config.clone())?;
    let mut hash = genesis(&expected.ledger_id, &encode(config)?);
    let mut sequence = 0i64;
    for (index, descriptor) in manifest.segments.iter().enumerate() {
        let remaining = total.checked_sub(ledger.journal().len()).context("Segment length overflow")?;
        let expected_count = remaining.min(SEGMENT_EVENTS);
        ensure!(descriptor.first_sequence == sequence + 1
            && descriptor.last_sequence == sequence + i64::try_from(expected_count)?
            && descriptor.previous_hash == hash
            && (1..=MAX_SEGMENT_BYTES).contains(&descriptor.bytes),
            "Segmented backup boundary mismatch");
        let payload = read_bounded_file(&directory.join(segment_name(index)), MAX_SEGMENT_BYTES)?;
        ensure!(payload.len() == descriptor.bytes
            && hex::encode(Sha256::digest(&payload)) == descriptor.sha256, "Segment byte digest mismatch");
        let events: Vec<JournalEvent> = serde_json::from_slice(&payload)?;
        ensure!(events.len() == expected_count && serde_json::to_vec(&events)? == payload,
            "Noncanonical segment or event count mismatch");
        for event in events {
            sequence += 1;
            hash = event_digest(sequence, &hash, &encode(&event)?);
            ensure!(ledger.apply(event)? == ApplyOutcome::Applied, "Duplicate accepted segment event");
        }
        ensure!(sequence == descriptor.last_sequence && hash == descriptor.last_hash,
            "Segment economic journal head mismatch");
    }
    ensure!(sequence == expected.head.sequence && hash == expected.head.hash,
        "Segmented backup final trusted checkpoint mismatch");
    Ok((ledger, SegmentedBackupReceipt {
        checkpoint: expected.clone(), segments: count,
        manifest_sha256: hex::encode(Sha256::digest(&bytes)),
    }))
}

fn validate_identity(ledger_id: &str, config: &PaperConfig) -> Result<()> {
    ensure!(
        !ledger_id.is_empty()
            && ledger_id.len() <= 128
            && ledger_id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.' | b':')),
        "Invalid paper ledger identity"
    );
    PaperLedger::new(config.clone())?;
    Ok(())
}

fn encode(value: &impl serde::Serialize) -> Result<String> {
    let json = serde_json::to_string(value)?;
    ensure!(json.len() <= MAX_PAYLOAD_BYTES, "Paper journal payload too large");
    Ok(json)
}

/// Length-framed fields and separate versioned domains avoid concatenation
/// ambiguity. These are integrity checks, not signatures or authentication.
fn digest(parts: &[&[u8]]) -> String {
    let mut hasher = Sha256::new();
    for part in parts {
        hasher.update((part.len() as u64).to_be_bytes());
        hasher.update(part);
    }
    hex::encode(hasher.finalize())
}

fn genesis(ledger_id: &str, config_json: &str) -> String {
    digest(&[
        b"trading-paper-ledger/v1/genesis",
        ledger_id.as_bytes(),
        config_json.as_bytes(),
    ])
}

fn event_digest(sequence: i64, previous_hash: &str, payload: &str) -> String {
    digest(&[
        b"trading-paper-ledger/v1/event",
        &sequence.to_be_bytes(),
        previous_hash.as_bytes(),
        payload.as_bytes(),
    ])
}

fn validate_checkpoint(ledger_id: &str, checkpoint: &JournalCheckpoint) -> Result<()> {
    ensure!(checkpoint.ledger_id == ledger_id, "Paper checkpoint account mismatch");
    ensure!(
        (0..=MAX_EVENTS).contains(&checkpoint.head.sequence)
            && checkpoint.head.hash.len() == 64
            && checkpoint.head.hash.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)),
        "Invalid paper checkpoint"
    );
    Ok(())
}

/// A valid newer head must contain the exact trusted prefix. A matching
/// sequence with different bytes indicates a fork, not a legitimate extension.
fn check_prefix(checkpoint: &JournalCheckpoint, sequence: i64, hash: &str) -> Result<bool> {
    if checkpoint.head.sequence != sequence {
        return Ok(false);
    }
    ensure!(checkpoint.head.hash == hash, "Paper journal diverges from trusted checkpoint");
    Ok(true)
}

fn replay_with_head(
    config: &PaperConfig,
    ledger_id: &str,
    events: &[JournalEvent],
    floor: Option<&JournalCheckpoint>,
) -> Result<(JournalHead, PaperLedger)> {
    ensure!(events.len() <= MAX_EVENTS as usize, "Paper journal capacity exceeded");
    let mut ledger = PaperLedger::new(config.clone())?;
    let mut hash = genesis(ledger_id, &encode(config)?);
    let mut matched = false;
    if let Some(checkpoint) = floor {
        validate_checkpoint(ledger_id, checkpoint)?;
        matched = check_prefix(checkpoint, 0, &hash)?;
    }
    for (index, event) in events.iter().enumerate() {
        let sequence = i64::try_from(index)? + 1;
        hash = event_digest(sequence, &hash, &encode(event)?);
        ensure!(
            ledger.apply(event.clone())? == ApplyOutcome::Applied,
            "Duplicate accepted paper event"
        );
        if let Some(checkpoint) = floor {
            matched |= check_prefix(checkpoint, sequence, &hash)?;
        }
    }
    ensure!(floor.is_none() || matched, "Trusted paper checkpoint not found");
    Ok((JournalHead { sequence: i64::try_from(events.len())?, hash }, ledger))
}
