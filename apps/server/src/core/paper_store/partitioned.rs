//! Experimental partitioned local PAPER journal. SQLite commits the active
//! tail and immutable segment references together. Segment files are durable
//! before a reference can commit. No real account or network operations.

use super::{
    check_prefix, data_version, encode, event_digest, genesis, normalized_sql,
    read_bounded_file, sync_directory, validate_identity, write_new, AccountSnapshot,
    ApplyOutcome, BatchReceipt, EncodedAppend, JournalCheckpoint, JournalEvent,
    JournalHead, JournalTransferInput, PaperConfig, PaperLedger, PaperStore,
    SegmentDescriptor, MAX_BATCH_EVENTS, MAX_SEGMENT_BYTES, SEGMENT_EVENTS,
};
use anyhow::{ensure, Context, Result};
use serde::Serialize;
use sha2::{Digest, Sha256};
use sqlx::{
    pool::PoolConnection,
    sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous},
    Acquire, QueryBuilder, Row, Sqlite, SqlitePool, Transaction,
};
use std::{fs, path::{Path, PathBuf}, time::{Duration, SystemTime}};
use uuid::Uuid;

/// Separate, finite resource ceiling; the original v1 format is unchanged.
pub const MAX_PARTITION_EVENTS: i64 = 1_048_576;

const META: &str = "CREATE TABLE partition_meta (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, ledger_id TEXT NOT NULL, config_json TEXT NOT NULL, head_seq INTEGER NOT NULL CHECK(head_seq>=0), head_hash TEXT NOT NULL CHECK(length(head_hash)=64))";
const SEALED: &str = "CREATE TABLE partition_segments (first_seq INTEGER PRIMARY KEY CHECK(first_seq>0), descriptor TEXT NOT NULL CHECK(length(CAST(descriptor AS BLOB))<=4096))";
const TAIL: &str = "CREATE TABLE partition_tail (seq INTEGER PRIMARY KEY CHECK(seq>0), event_id TEXT NOT NULL, payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB))<=4096), prev_hash TEXT NOT NULL CHECK(length(prev_hash)=64), event_hash TEXT NOT NULL CHECK(length(event_hash)=64))";

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct PartitionReceipt {
    pub mode: &'static str,
    pub live_orders_enabled: bool,
    pub checkpoint: JournalCheckpoint,
    pub sealed_segments: usize,
    pub active_tail_events: usize,
    pub max_events: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PartitionState {
    pub receipt: PartitionReceipt,
    pub account: AccountSnapshot,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct FileStamp {
    bytes: u64,
    modified: SystemTime,
    #[cfg(unix)]
    device: u64,
    #[cfg(unix)]
    inode: u64,
}

struct Seal {
    descriptor: SegmentDescriptor,
    stamp: FileStamp,
}

struct Loaded {
    ledger: PaperLedger,
    head: JournalHead,
    seals: Vec<Seal>,
}

/// One pinned SQLite connection and a verified in-memory history. No cached
/// economic state is trusted across restart. A failed/canceled operation
/// invalidates this handle. Exclusive trusted local filesystem required.
pub struct PartitionedPaperStore {
    directory: PathBuf,
    pool: SqlitePool,
    connection: PoolConnection<Sqlite>,
    ledger: PaperLedger,
    ledger_id: String,
    head: JournalHead,
    seals: Vec<Seal>,
    version: i64,
    poisoned: bool,
}

fn valid_hash(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn validate_head(head: &JournalHead) -> Result<()> {
    ensure!((0..=MAX_PARTITION_EVENTS).contains(&head.sequence) && valid_hash(&head.hash),
        "Invalid partitioned journal head");
    Ok(())
}

fn validate_anchor(config: &PaperConfig, expected: &JournalCheckpoint) -> Result<()> {
    validate_identity(&expected.ledger_id, config)?;
    validate_head(&expected.head)
}

pub fn read_partition_input(path: &Path) -> Result<JournalTransferInput> {
    let raw = read_bounded_file(path, 16 * 1024)?;
    let input: JournalTransferInput = serde_json::from_slice(&raw)?;
    validate_anchor(&input.config, &input.checkpoint)?;
    Ok(input)
}

fn receipt(id: &str, head: &JournalHead, sealed: usize) -> PartitionReceipt {
    PartitionReceipt {
        mode: "local_partitioned_paper_journal", live_orders_enabled: false,
        checkpoint: JournalCheckpoint { ledger_id: id.to_owned(), head: head.clone() },
        sealed_segments: sealed,
        active_tail_events: (head.sequence as usize) % SEGMENT_EVENTS,
        max_events: MAX_PARTITION_EVENTS,
    }
}

fn segment_path(directory: &Path, d: &SegmentDescriptor) -> PathBuf {
    directory.join("segments").join(format!("segment-{:012}-{}.json", d.first_sequence, d.sha256))
}

fn stamp(path: &Path) -> Result<FileStamp> {
    let m = fs::symlink_metadata(path)?;
    ensure!(m.file_type().is_file(), "Partition segment is not a regular file");
    #[cfg(unix)]
    use std::os::unix::fs::MetadataExt;
    Ok(FileStamp {
        bytes: m.len(), modified: m.modified()?,
        #[cfg(unix)]
        device: m.dev(),
        #[cfg(unix)]
        inode: m.ino(),
    })
}

fn check_files(directory: &Path, seals: &[Seal]) -> Result<()> {
    for seal in seals {
        ensure!(stamp(&segment_path(directory, &seal.descriptor))? == seal.stamp,
            "Sealed segment changed; reopen and fully audit");
    }
    Ok(())
}

fn publish_segment(directory: &Path, d: &SegmentDescriptor, payload: &[u8]) -> Result<Seal> {
    let path = segment_path(directory, d);
    let staging = directory.join("segments").join(format!(".pending-{}", Uuid::new_v4()));
    // The catalog transaction already owns the SQLite writer lock. An
    // identical orphan from a previous failed commit may be reused; never
    // replace a different file or automatically delete an orphan.
    match fs::symlink_metadata(&path) {
        Ok(_) => ensure!(read_bounded_file(&path, MAX_SEGMENT_BYTES)? == payload,
            "Conflicting pre-existing segment bytes"),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            write_new(&staging, payload)?;
            let linked = fs::hard_link(&staging, &path);
            match linked {
                Ok(()) => {}
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                    ensure!(read_bounded_file(&path, MAX_SEGMENT_BYTES)? == payload,
                        "Conflicting segment publication");
                }
                Err(e) => return Err(e.into()),
            }
            fs::remove_file(&staging)?;
        }
        Err(e) => return Err(e.into()),
    }
    fs::File::open(&path)?.sync_all()?;
    sync_directory(&directory.join("segments"))?;
    let saved = stamp(&path)?;
    ensure!(read_bounded_file(&path, MAX_SEGMENT_BYTES)? == payload
        && stamp(&path)? == saved, "Segment readback changed");
    Ok(Seal { descriptor: d.clone(), stamp: saved })
}

async fn connect(directory: &Path, readonly: bool) -> Result<SqlitePool> {
    ensure!(cfg!(unix), "Partitioned paper storage currently requires Unix");
    ensure!(fs::symlink_metadata(directory)?.file_type().is_dir()
        && fs::symlink_metadata(directory.join("segments"))?.file_type().is_dir(),
        "Invalid partitioned journal directory");
    let path = directory.join("catalog.sqlite");
    ensure!(fs::symlink_metadata(&path)?.file_type().is_file(), "Invalid partition catalog file");
    let mut options = SqliteConnectOptions::new().filename(path).create_if_missing(false)
        .busy_timeout(Duration::from_secs(5)).read_only(readonly);
    if readonly { options = options.pragma("query_only", "ON"); }
    else { options = options.journal_mode(SqliteJournalMode::Wal).synchronous(SqliteSynchronous::Full); }
    Ok(SqlitePoolOptions::new().max_connections(1).connect_with(options).await?)
}

async fn check_schema(tx: &mut Transaction<'_, Sqlite>, readonly: bool) -> Result<()> {
    let mode: String = sqlx::query_scalar("PRAGMA main.journal_mode").fetch_one(&mut **tx).await?;
    // A standalone native backup may be in DELETE mode for read-only audit.
    // Writable open explicitly enables WAL/FULL before accepting events.
    ensure!(mode.eq_ignore_ascii_case("wal") || (readonly && mode.eq_ignore_ascii_case("delete")),
        "Partition catalog requires WAL for writes");
    if !readonly {
        let sync: i64 = sqlx::query_scalar("PRAGMA main.synchronous").fetch_one(&mut **tx).await?;
        ensure!(sync >= 2, "Partition catalog requires FULL sync");
    }
    let rows = sqlx::query("SELECT type,name,tbl_name,sql FROM main.sqlite_schema ORDER BY name LIMIT 4")
        .fetch_all(&mut **tx).await?;
    ensure!(rows.len() == 3, "Unexpected partition catalog schema");
    for row in rows {
        let name: String = row.try_get("name")?;
        let ddl = match name.as_str() {
            "partition_meta" => META,
            "partition_segments" => SEALED,
            "partition_tail" => TAIL,
            _ => anyhow::bail!("Unknown partition catalog object"),
        };
        let sql: String = row.try_get("sql")?;
        ensure!(row.try_get::<String,_>("type")? == "table"
            && row.try_get::<String,_>("tbl_name")? == name
            && normalized_sql(&sql) == normalized_sql(ddl), "Partition catalog schema differs");
    }
    let integrity: String = sqlx::query_scalar("PRAGMA main.integrity_check(1)").fetch_one(&mut **tx).await?;
    ensure!(integrity == "ok", "Partition catalog integrity check failed");
    Ok(())
}

async fn read_head(tx: &mut Transaction<'_, Sqlite>, id: &str, config: &PaperConfig) -> Result<JournalHead> {
    let rows = sqlx::query(
        "SELECT id,version,ledger_id,CASE WHEN length(CAST(config_json AS BLOB))<=4096 THEN config_json END AS config_json,head_seq,head_hash FROM partition_meta LIMIT 2"
    ).fetch_all(&mut **tx).await?;
    ensure!(rows.len() == 1, "Invalid partition metadata count");
    let row = &rows[0];
    ensure!(row.try_get::<i64,_>("id")? == 1 && row.try_get::<i64,_>("version")? == 1
        && row.try_get::<String,_>("ledger_id")? == id
        && row.try_get::<Option<String>,_>("config_json")?.as_deref() == Some(encode(config)?.as_str()),
        "Partition identity or configuration mismatch");
    let head = JournalHead { sequence: row.try_get("head_seq")?, hash: row.try_get("head_hash")? };
    validate_head(&head)?;
    Ok(head)
}

fn replay_event(ledger: &mut PaperLedger, seq: &mut i64, hash: &mut String,
    event: JournalEvent, floor: &JournalCheckpoint, matched: &mut bool,
) -> Result<()> {
    *seq += 1;
    *hash = event_digest(*seq, hash, &encode(&event)?);
    ensure!(ledger.apply(event)? == ApplyOutcome::Applied, "Duplicate accepted partition event");
    *matched |= check_prefix(floor, *seq, hash)?;
    Ok(())
}

async fn load(tx: &mut Transaction<'_, Sqlite>, directory: &Path, config: &PaperConfig,
    floor: &JournalCheckpoint,
) -> Result<Loaded> {
    let head = read_head(tx, &floor.ledger_id, config).await?;
    ensure!(head.sequence >= floor.head.sequence, "Partition catalog rolled back");
    let sealed_count = head.sequence as usize / SEGMENT_EVENTS;
    let tail_count = head.sequence as usize % SEGMENT_EVENTS;
    let mut ledger = PaperLedger::new(config.clone())?;
    let mut seq = 0i64;
    let mut hash = genesis(&floor.ledger_id, &encode(config)?);
    let mut matched = check_prefix(floor, 0, &hash)?;
    let mut seals = Vec::with_capacity(sealed_count);
    let rows = sqlx::query(
        "SELECT first_seq, CASE WHEN length(CAST(descriptor AS BLOB))<=4096 THEN descriptor END AS descriptor FROM partition_segments ORDER BY first_seq LIMIT ?"
    ).bind(i64::try_from(sealed_count)? + 1).fetch_all(&mut **tx).await?;
    ensure!(rows.len() == sealed_count, "Partition segment count mismatch");
    for row in rows {
        let raw: String = row.try_get::<Option<String>,_>("descriptor")?.context("Invalid segment descriptor")?;
        let d: SegmentDescriptor = serde_json::from_str(&raw)?;
        ensure!(encode(&d)? == raw && d.first_sequence == seq + 1
            && row.try_get::<i64,_>("first_seq")? == d.first_sequence
            && d.last_sequence == seq + SEGMENT_EVENTS as i64 && d.previous_hash == hash
            && valid_hash(&d.sha256) && valid_hash(&d.last_hash)
            && (1..=MAX_SEGMENT_BYTES).contains(&d.bytes), "Partition segment boundary mismatch");
        let path = segment_path(directory, &d);
        let saved = stamp(&path)?;
        let bytes = read_bounded_file(&path, MAX_SEGMENT_BYTES)?;
        ensure!(stamp(&path)? == saved && bytes.len() == d.bytes
            && hex::encode(Sha256::digest(&bytes)) == d.sha256, "Sealed segment digest mismatch");
        let events: Vec<JournalEvent> = serde_json::from_slice(&bytes)?;
        ensure!(events.len() == SEGMENT_EVENTS && serde_json::to_vec(&events)? == bytes,
            "Noncanonical sealed segment");
        for event in events { replay_event(&mut ledger, &mut seq, &mut hash, event, floor, &mut matched)?; }
        ensure!(seq == d.last_sequence && hash == d.last_hash, "Sealed segment head mismatch");
        seals.push(Seal { descriptor: d, stamp: saved });
    }
    let rows = tail_rows(tx, tail_count).await?;
    for row in rows {
        let payload: String = row.try_get::<Option<String>,_>("payload")?.context("Invalid tail payload")?;
        let event: JournalEvent = serde_json::from_str(&payload)?;
        ensure!(row.try_get::<i64,_>("seq")? == seq+1 && encode(&event)? == payload
            && row.try_get::<String,_>("event_id")? == event.event_id
            && row.try_get::<String,_>("prev_hash")? == hash, "Partition tail sequence or payload mismatch");
        replay_event(&mut ledger, &mut seq, &mut hash, event, floor, &mut matched)?;
        ensure!(row.try_get::<String,_>("event_hash")? == hash, "Partition tail hash mismatch");
    }
    ensure!(matched && seq == head.sequence && hash == head.hash, "Partition trusted head mismatch");
    Ok(Loaded { ledger, head, seals })
}

async fn tail_rows(tx: &mut Transaction<'_, Sqlite>, count: usize) -> Result<Vec<sqlx::sqlite::SqliteRow>> {
    let rows = sqlx::query(
        "SELECT seq,event_id,CASE WHEN length(CAST(payload AS BLOB))<=4096 THEN payload END AS payload,prev_hash,event_hash FROM partition_tail ORDER BY seq LIMIT ?"
    ).bind(i64::try_from(count)?+1).fetch_all(&mut **tx).await?;
    ensure!(rows.len() == count, "Partition active tail count mismatch");
    Ok(rows)
}

async fn check_cache(tx: &mut Transaction<'_, Sqlite>, directory: &Path, id: &str,
    config: &PaperConfig, head: &JournalHead, seals: &[Seal], version: i64,
) -> Result<()> {
    ensure!(data_version(tx).await? == version, "External catalog commit; reopen and audit");
    ensure!(read_head(tx,id,config).await? == *head, "Partition cached head changed");
    check_files(directory, seals)?;
    ensure!(data_version(tx).await? == version, "External catalog commit; reopen and audit");
    Ok(())
}

async fn prefix_hash(tx: &mut Transaction<'_, Sqlite>, id: &str, ledger: &PaperLedger,
    seals: &[Seal], seq: i64,
) -> Result<String> {
    if seq == 0 { return Ok(genesis(id, &encode(ledger.config())?)); }
    let index = usize::try_from(seq-1)? / SEGMENT_EVENTS;
    if let Some(seal) = seals.get(index) {
        let d = &seal.descriptor;
        let mut hash = d.previous_hash.clone();
        for n in d.first_sequence..=seq {
            hash = event_digest(n,&hash,&encode(&ledger.journal()[usize::try_from(n-1)?])?);
        }
        Ok(hash)
    } else {
        Ok(sqlx::query_scalar("SELECT event_hash FROM partition_tail WHERE seq=?").bind(seq)
            .fetch_one(&mut **tx).await?)
    }
}

impl PartitionedPaperStore {
    pub(crate) fn genesis_checkpoint(id: &str, config: &PaperConfig) -> Result<JournalCheckpoint> {
        validate_identity(id, config)?;
        Ok(JournalCheckpoint { ledger_id: id.to_owned(), head: JournalHead {
            sequence: 0, hash: genesis(id, &encode(config)?),
        }})
    }

    /// A read-only exact-prefix audit against independently reconstructed events.
    /// An optional floor may be older than the current complete prefix.
    pub(crate) async fn verify_replay_prefix(
        directory: &Path, id: &str, expected: &PaperLedger,
        floor: Option<&JournalCheckpoint>, exact: bool,
    ) -> Result<PartitionState> {
        let genesis = Self::genesis_checkpoint(id, expected.config())?;
        let floor = floor.unwrap_or(&genesis);
        validate_anchor(expected.config(), floor)?;
        ensure!(floor.ledger_id == id, "Partition replay identity mismatch");
        let pool = connect(directory, true).await?;
        let mut tx = pool.begin().await?;
        check_schema(&mut tx, true).await?;
        let loaded = load(&mut tx, directory, expected.config(), floor).await?;
        ensure!(expected.journal().get(..loaded.ledger.journal().len()) == Some(loaded.ledger.journal()),
            "Stored partition history is not the expected replay prefix");
        let account = loaded.ledger.snapshot()?;
        if exact {
            ensure!(loaded.ledger.journal().len() == expected.journal().len()
                && account == expected.snapshot()?, "Stored partition replay differs");
        }
        let state = PartitionState { receipt: receipt(id, &loaded.head, loaded.seals.len()), account };
        tx.commit().await?;
        pool.close().await;
        Ok(state)
    }
    pub async fn create(directory: &Path, id: &str, config: PaperConfig) -> Result<Self> {
        ensure!(cfg!(unix), "Partitioned paper storage currently requires Unix");
        validate_identity(id, &config)?;
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(directory).context("New partition directory required")?;
        let directory = fs::canonicalize(directory)?;
        builder.create(directory.join("segments"))?;
        write_new(&directory.join("catalog.sqlite"), b"")?;
        let pool = connect(&directory, false).await?;
        let mut tx = pool.begin().await?;
        for ddl in [META, SEALED, TAIL] { sqlx::query(ddl).execute(&mut *tx).await?; }
        let hash = genesis(id, &encode(&config)?);
        sqlx::query("INSERT INTO partition_meta VALUES (1,1,?,?,0,?)")
            .bind(id).bind(encode(&config)?).bind(&hash).execute(&mut *tx).await?;
        tx.commit().await?;
        sync_directory(&directory.join("segments"))?;
        sync_directory(&directory)?;
        if let Some(parent) = directory.parent() { sync_directory(parent)?; }
        pool.close().await;
        let floor = JournalCheckpoint { ledger_id:id.to_owned(), head:JournalHead{sequence:0,hash} };
        Self::open(&directory, config, floor).await
    }

    /// Accept a newer verified extension of the retained checkpoint after restart.
    pub async fn open(directory: &Path, config: PaperConfig, floor: JournalCheckpoint) -> Result<Self> {
        validate_anchor(&config,&floor)?;
        let pool = connect(directory,false).await?;
        let directory = fs::canonicalize(directory)?;
        let mut connection = pool.acquire().await?;
        let mut tx = connection.begin().await?;
        let version = data_version(&mut tx).await?;
        check_schema(&mut tx,false).await?;
        let loaded = load(&mut tx,&directory,&config,&floor).await?;
        ensure!(data_version(&mut tx).await? == version, "Catalog changed during audit");
        tx.commit().await?;
        Ok(Self { directory,pool,connection,ledger:loaded.ledger,ledger_id:floor.ledger_id,
            head:loaded.head,seals:loaded.seals,version,poisoned:false })
    }

    /// Independent read-only full audit at an exact externally retained head.
    pub async fn verify(directory: &Path, config: &PaperConfig, expected: &JournalCheckpoint) -> Result<PartitionState> {
        validate_anchor(config,expected)?;
        let pool = connect(directory,true).await?;
        let mut tx = pool.begin().await?;
        check_schema(&mut tx,true).await?;
        let loaded = load(&mut tx,directory,config,expected).await?;
        ensure!(loaded.head == expected.head, "Partition audit requires exact head");
        let state = PartitionState { receipt:receipt(&expected.ledger_id,&loaded.head,loaded.seals.len()),
            account:loaded.ledger.snapshot()? };
        tx.commit().await?;
        pool.close().await;
        Ok(state)
    }

    /// Cached observation, not an independent full economic replay.
    pub async fn checked_state(&mut self) -> Result<PartitionState> {
        ensure!(!self.poisoned, "Partition writer invalidated");
        self.poisoned = true;
        let mut tx = self.connection.begin().await?;
        check_cache(&mut tx,&self.directory,&self.ledger_id,self.ledger.config(),&self.head,&self.seals,self.version).await?;
        let result = PartitionState { receipt:receipt(&self.ledger_id,&self.head,self.seals.len()), account:self.ledger.snapshot()? };
        tx.commit().await?;
        self.poisoned = false;
        Ok(result)
    }

    /// New events and any sealed segment reference commit together. No
    /// committed historical payload is discarded; only the now-sealed tail
    /// rows are removed from the catalog. Exact prior segment retries no-op.
    pub async fn append(&mut self, expected:&JournalCheckpoint, events:&[JournalEvent]) -> Result<BatchReceipt> {
        ensure!(!self.poisoned, "Partition writer invalidated");
        self.poisoned = true;
        let result = self.append_inner(expected,events).await?;
        self.poisoned = false;
        Ok(result)
    }

    async fn append_inner(&mut self, expected:&JournalCheckpoint, events:&[JournalEvent]) -> Result<BatchReceipt> {
        validate_anchor(self.ledger.config(),expected)?;
        ensure!(expected.ledger_id == self.ledger_id && (1..=SEGMENT_EVENTS).contains(&events.len()),
            "Invalid partition append identity or length");
        let end = expected.head.sequence.checked_add(i64::try_from(events.len())?).context("Partition sequence overflow")?;
        ensure!(end<=MAX_PARTITION_EVENTS && expected.head.sequence<=self.head.sequence,
            "Partition capacity or checkpoint ahead");
        let mut tx = self.connection.begin().await?;
        check_cache(&mut tx,&self.directory,&self.ledger_id,self.ledger.config(),&self.head,&self.seals,self.version).await?;
        let mut hash = prefix_hash(&mut tx,&self.ledger_id,&self.ledger,&self.seals,expected.head.sequence).await?;
        ensure!(hash==expected.head.hash,"Partition checkpoint diverges");
        let mut encoded=Vec::with_capacity(events.len());
        for (i,event) in events.iter().enumerate() {
            let sequence=expected.head.sequence+i64::try_from(i)?+1;
            let payload=encode(event)?;
            let next=event_digest(sequence,&hash,&payload);
            encoded.push(EncodedAppend{sequence,event_id:event.event_id.clone(),payload,previous_hash:hash,hash:next.clone()});
            hash=next;
        }
        let batch_end=JournalCheckpoint{ledger_id:self.ledger_id.clone(),head:JournalHead{sequence:end,hash}};
        if expected.head.sequence!=self.head.sequence {
            ensure!(self.ledger.journal().get(usize::try_from(expected.head.sequence)?..usize::try_from(end)?)==Some(events),
                "Stale or conflicting partition retry");
            tx.rollback().await?;
            return Ok(BatchReceipt{outcome:ApplyOutcome::Duplicate,batch_end,
                current_head:JournalCheckpoint{ledger_id:self.ledger_id.clone(),head:self.head.clone()}});
        }
        let staged=self.ledger.prepare_append(events)?;
        // Upgrade the same WAL snapshot to a writer before publishing files.
        let locked=sqlx::query("UPDATE partition_meta SET head_seq=head_seq WHERE id=1").execute(&mut *tx).await?;
        ensure!(locked.rows_affected()==1 && data_version(&mut tx).await?==self.version,"Partition writer changed");
        for chunk in encoded.chunks(MAX_BATCH_EVENTS) {
            let mut q=QueryBuilder::<Sqlite>::new("INSERT INTO partition_tail(seq,event_id,payload,prev_hash,event_hash) ");
            q.push_values(chunk,|mut row,item| {
                row.push_bind(item.sequence).push_bind(item.event_id.as_str()).push_bind(item.payload.as_str())
                    .push_bind(item.previous_hash.as_str()).push_bind(item.hash.as_str());
            });
            ensure!(q.build().execute(&mut *tx).await?.rows_affected()==chunk.len() as u64,"Partition insert mismatch");
        }

        let sealed_events=self.seals.len()*SEGMENT_EVENTS;
        let mut pending=self.ledger.journal()[sealed_events..].to_vec();
        pending.extend_from_slice(events);
        let mut base_hash=self.seals.last().map(|s|s.descriptor.last_hash.clone())
            .unwrap_or(genesis(&self.ledger_id,&encode(self.ledger.config())?));
        let mut new_seal=None;
        let mut sealed_end=i64::try_from(sealed_events)?;
        if pending.len()>=SEGMENT_EVENTS {
            let first=sealed_end+1;
            let previous_hash=base_hash.clone();
            for event in &pending[..SEGMENT_EVENTS] {
                sealed_end+=1;
                base_hash=event_digest(sealed_end,&base_hash,&encode(event)?);
            }
            let bytes=serde_json::to_vec(&pending[..SEGMENT_EVENTS])?;
            ensure!(bytes.len()<=MAX_SEGMENT_BYTES,"Sealed payload exceeds byte limit");
            let descriptor=SegmentDescriptor{first_sequence:first,last_sequence:sealed_end,previous_hash,
                last_hash:base_hash.clone(),bytes:bytes.len(),sha256:hex::encode(Sha256::digest(&bytes))};
            let stored:String=sqlx::query_scalar("SELECT event_hash FROM partition_tail WHERE seq=?")
                .bind(sealed_end).fetch_one(&mut *tx).await?;
            ensure!(stored==base_hash,"Sealed boundary differs from catalog");
            let seal=publish_segment(&self.directory,&descriptor,&bytes)?;
            let result=sqlx::query("INSERT INTO partition_segments VALUES (?,?)")
                .bind(first).bind(encode(&descriptor)?).execute(&mut *tx).await?;
            ensure!(result.rows_affected()==1,"Partition segment reference insert mismatch");
            let removed=sqlx::query("DELETE FROM partition_tail WHERE seq<=?").bind(sealed_end).execute(&mut *tx).await?;
            ensure!(removed.rows_affected()==SEGMENT_EVENTS as u64,"Partition seal row count mismatch");
            drop(pending.drain(..SEGMENT_EVENTS));
            new_seal=Some(seal);
        }
        ensure!(pending.len()<SEGMENT_EVENTS,"Unsealed partition tail exceeds bound");
        let updated=sqlx::query("UPDATE partition_meta SET head_seq=?,head_hash=? WHERE id=1 AND head_seq=? AND head_hash=?")
            .bind(end).bind(&batch_end.head.hash).bind(self.head.sequence).bind(&self.head.hash).execute(&mut *tx).await?;
        ensure!(updated.rows_affected()==1,"Partition head compare-and-swap failed");
        // Read back the complete bounded active tail, including any old rows
        // that were not sealed, before acknowledging the transaction.
        let rows=tail_rows(&mut tx,pending.len()).await?;
        for (i,(row,event)) in rows.iter().zip(&pending).enumerate() {
            let seq=sealed_end+i64::try_from(i)?+1;
            let payload=encode(event)?;
            let next=event_digest(seq,&base_hash,&payload);
            ensure!(row.try_get::<i64,_>("seq")?==seq && row.try_get::<String,_>("event_id")?==event.event_id
                && row.try_get::<Option<String>,_>("payload")?.as_deref()==Some(payload.as_str())
                && row.try_get::<String,_>("prev_hash")?==base_hash && row.try_get::<String,_>("event_hash")?==next,
                "Partition tail readback mismatch");
            base_hash=next;
        }
        ensure!(base_hash==batch_end.head.hash && read_head(&mut tx,&self.ledger_id,self.ledger.config()).await?==batch_end.head,
            "Partition final head readback mismatch");
        check_files(&self.directory,&self.seals)?;
        if let Some(seal)=&new_seal { ensure!(stamp(&segment_path(&self.directory,&seal.descriptor))?==seal.stamp,
            "New seal changed before commit"); }
        tx.commit().await?;
        self.ledger.commit_append(staged);
        self.head=batch_end.head.clone();
        if let Some(seal)=new_seal { self.seals.push(seal); }
        Ok(BatchReceipt{outcome:ApplyOutcome::Applied,current_head:batch_end.clone(),batch_end})
    }

    pub async fn close(self) {
        let Self{pool,connection,..}=self;
        drop(connection);
        pool.close().await;
    }
}

/// Migrate an independently pinned v1 source without modifying it. Partial
/// destination after failure is never automatically promoted or reused.
pub async fn migrate_v1(source:&Path,destination:&Path,config:&PaperConfig,expected:&JournalCheckpoint) -> Result<PartitionState> {
    let store=PaperStore::open_read_only_with_checkpoint(source,&expected.ledger_id,config.clone(),expected.clone()).await?;
    let mut tx=store.pool.begin().await?;
    let (ledger,head)=store.load(&mut tx).await?;
    ensure!(head==expected.head,"Migration requires exact v1 source head");
    tx.commit().await?;
    store.close().await;
    let mut target=PartitionedPaperStore::create(destination,&expected.ledger_id,config.clone()).await?;
    let mut current=target.checked_state().await?.receipt.checkpoint;
    for chunk in ledger.journal().chunks(SEGMENT_EVENTS) {
        current=target.append(&current,chunk).await?.current_head;
    }
    ensure!(current==*expected,"Migrated journal head differs");
    target.close().await;
    let verified=PartitionedPaperStore::verify(destination,config,expected).await?;
    ensure!(verified.account==ledger.snapshot()?,"Migrated economic account differs");
    Ok(verified)
}
