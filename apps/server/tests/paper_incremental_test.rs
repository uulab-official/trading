use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::{Path, PathBuf};
use trading_server::core::{
    paper_ledger::{Action, ApplyOutcome, JournalEvent, LedgerError, OrderTerms, PaperConfig, Side},
    paper_store::PaperStore,
};
use uuid::Uuid;

struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("paper-incremental-{}", Uuid::new_v4()));
        std::fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn db(&self) -> PathBuf { self.0.join("paper.sqlite") }
}

impl Drop for TempDir {
    fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
}

fn config() -> PaperConfig {
    PaperConfig { quote_asset: "USDT".into(), initial_cash: 1000, max_order_cost: 1000,
        max_asset_cost: 1000, max_assets: 2, max_realized_loss: 100 }
}

fn buy(id: &str) -> JournalEvent {
    JournalEvent { event_id: id.into(), action: Action::Submit(OrderTerms {
        order_id: id.into(), asset: "BTC".into(), side: Side::Buy, lots: 3,
        limit_price: 100, max_fee: 10,
    }) }
}

fn fill(id: &str, order: &str, lots: u64) -> JournalEvent {
    JournalEvent { event_id: id.into(), action: Action::Fill {
        order_id: order.into(), lots, price: 90, fee: 3,
    } }
}

fn halt(id: &str) -> JournalEvent {
    JournalEvent { event_id: id.into(), action: Action::HaltBuys }
}

async fn sql(path: &Path, statement: &str) {
    let pool = SqlitePoolOptions::new().max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path).create_if_missing(false))
        .await.unwrap();
    sqlx::query(statement).execute(&pool).await.unwrap();
    pool.close().await;
}

#[tokio::test]
async fn incremental_suffix_and_duplicate_retry_match_independent_full_replay() {
    let dir = TempDir::new();
    let comparison = TempDir::new();
    let mut writer = PaperStore::create(&dir.db(), "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let reference = PaperStore::create(&comparison.db(), "account", config()).await.unwrap();
    let genesis = writer.checked_state().await.unwrap().checkpoint;
    let events = [buy("buy"), fill("fill", "buy", 1)];
    let receipt = writer.append(&genesis, &events).await.unwrap();
    assert_eq!(receipt.outcome, ApplyOutcome::Applied);
    for event in &events { reference.apply(event.clone()).await.unwrap(); }
    let mut checkpoint = receipt.current_head.clone();
    for index in 0..10 {
        let e = halt(&format!("halt-{index}"));
        checkpoint = writer.append(&checkpoint, &[e.clone()]).await.unwrap().current_head;
        reference.apply(e).await.unwrap();
    }
    let retried = writer.append(&genesis, &events).await.unwrap();
    assert_eq!(retried.outcome, ApplyOutcome::Duplicate);
    assert_eq!(retried.batch_end, receipt.batch_end);
    assert_eq!(retried.current_head, checkpoint);
    let state = writer.checked_state().await.unwrap();
    assert_eq!(state.account.cash, 907);
    assert_eq!(state.account.reserved_cash, 0);
    assert!(state.account.buys_halted);
    let independently_verified = reference.audit().await.unwrap();
    assert_eq!(state.account, independently_verified.account);
    assert_eq!(state.checkpoint.head, independently_verified.head);
    writer.close().await;
    let reopened = PaperStore::open_with_checkpoint(&dir.db(), "account", config(), checkpoint).await.unwrap();
    assert_eq!(reopened.audit().await.unwrap(), independently_verified);
    reopened.close().await;
    reference.close().await;
}

#[tokio::test]
async fn external_commit_with_unchanged_head_invalidates_incremental_cache() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let head = writer.checked_state().await.unwrap().checkpoint;
    let receipt = writer.append(&head, &[buy("buy")]).await.unwrap();
    sql(&path, "UPDATE paper_events SET payload=replace(payload,'100','101') WHERE seq=1").await;
    assert!(writer.checked_state().await.is_err());
    assert!(writer.append(&receipt.current_head, &[halt("halt")]).await.is_err());
    writer.close().await;
    assert!(PaperStore::open(&path, "account", config()).await.is_err());
}

#[tokio::test]
async fn a_valid_external_writer_also_requires_full_reopen() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let head = writer.checked_state().await.unwrap().checkpoint;
    let other = PaperStore::open(&path, "account", config()).await.unwrap();
    other.apply(buy("other")).await.unwrap();
    let actual = other.checkpoint().await.unwrap();
    other.close().await;
    assert!(writer.append(&head, &[buy("local")]).await.is_err());
    writer.close().await;
    let mut reopened = PaperStore::open_with_checkpoint(&path, "account", config(), actual.clone())
        .await.unwrap().into_incremental().await.unwrap();
    assert_eq!(reopened.checked_state().await.unwrap().checkpoint, actual);
    assert!(reopened.append(&actual, &[halt("stop")]).await.is_ok());
    reopened.close().await;
}

#[tokio::test]
async fn invalid_later_event_leaves_database_unchanged_and_poisons_handle() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let before = writer.checked_state().await.unwrap();
    let error = writer.append(&before.checkpoint, &[buy("buy"), fill("overfill", "buy", 4)])
        .await.unwrap_err();
    assert_eq!(error.downcast_ref::<LedgerError>(), Some(&LedgerError::FillOutsideTerms));
    assert!(writer.checked_state().await.is_err());
    writer.close().await;
    let store = PaperStore::open(&path, "account", config()).await.unwrap();
    assert_eq!(store.checkpoint().await.unwrap(), before.checkpoint);
    assert_eq!(store.audit().await.unwrap().account, before.account);
    store.close().await;
}

#[tokio::test]
async fn refuses_unexpected_schema_before_enabling_cache() {
    let dir = TempDir::new();
    let path = dir.db();
    let store = PaperStore::create(&path, "account", config()).await.unwrap();
    sql(&path, "CREATE TRIGGER injected BEFORE INSERT ON paper_events BEGIN SELECT RAISE(ABORT,'injected'); END").await;
    assert!(store.into_incremental().await.is_err());
    sql(&path, "DROP TRIGGER injected").await;
    let store = PaperStore::open_read_only(&path, "account", config()).await.unwrap();
    assert!(store.into_incremental().await.is_err());
}

#[tokio::test]
async fn large_suffix_commits_once_and_matches_exact_replay_after_reopen() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let original = writer.checked_state().await.unwrap().checkpoint;
    let events: Vec<_> = (0..300).map(|i| halt(&format!("halt-{i}"))).collect();
    let receipt = writer.append(&original, &events).await.unwrap();
    assert_eq!(receipt.current_head.head.sequence, 300);
    let state = writer.checked_state().await.unwrap();
    writer.close().await;
    let store = PaperStore::open_with_checkpoint(&path, "account", config(), receipt.current_head).await.unwrap();
    assert_eq!(store.audit().await.unwrap().account, state.account);
    let backup = store.export_backup().await.unwrap();
    assert_eq!(backup.checkpoint, state.checkpoint);
    store.close().await;
}

#[tokio::test]
async fn partial_retry_never_appends_a_mixed_suffix() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let original = writer.checked_state().await.unwrap().checkpoint;
    let event = buy("buy");
    let receipt = writer.append(&original, &[event.clone()]).await.unwrap();
    assert!(writer.append(&original, &[event, halt("new")]).await.is_err());
    writer.close().await;
    let store = PaperStore::open(&path, "account", config()).await.unwrap();
    assert_eq!(store.checkpoint().await.unwrap(), receipt.current_head);
    store.close().await;
}

#[tokio::test]
async fn staged_closed_order_identity_rejects_reuse_and_rolls_back_every_event() {
    let dir = TempDir::new();
    let path = dir.db();
    let mut writer = PaperStore::create(&path, "account", config()).await.unwrap()
        .into_incremental().await.unwrap();
    let initial = writer.checked_state().await.unwrap();
    let canceled = JournalEvent {
        event_id: "cancel".into(), action: Action::Cancel { order_id: "buy".into() },
    };
    let mut reuse = buy("buy");
    reuse.event_id = "different-event".into();
    let error = writer.append(&initial.checkpoint, &[buy("buy"), canceled.clone(), reuse])
        .await.unwrap_err();
    assert_eq!(error.downcast_ref::<LedgerError>(), Some(&LedgerError::OrderIdConflict));
    writer.close().await;
    let store = PaperStore::open(&path, "account", config()).await.unwrap();
    assert_eq!(store.audit().await.unwrap().account, initial.account);
    let mut writer = store.into_incremental().await.unwrap();
    let accepted = writer.append(&initial.checkpoint, &[buy("buy"), canceled]).await.unwrap();
    let state = writer.checked_state().await.unwrap();
    assert_eq!(state.account.orders["buy"].status, trading_server::core::paper_ledger::Status::Canceled);
    assert_eq!(state.account.reserved_cash, 0);
    writer.close().await;
    let store = PaperStore::open_with_checkpoint(&path, "account", config(), accepted.current_head).await.unwrap();
    assert_eq!(store.audit().await.unwrap().account, state.account);
    store.close().await;
}
