use std::{fs, path::PathBuf, process::Command};
use trading_server::core::{
    paper_ledger::{Action, JournalEvent, OrderTerms, PaperConfig, PaperLedger, Side},
    paper_store::{JournalCheckpoint, JournalTransferInput, PaperStore, SEGMENT_EVENTS},
};
use uuid::Uuid;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("paper-segments-{}", Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

fn config() -> PaperConfig {
    PaperConfig {
        quote_asset: "USDT".into(), initial_cash: 1000, max_order_cost: 1000,
        max_asset_cost: 1000, max_assets: 2, max_realized_loss: 100,
    }
}

fn event(id: &str, action: Action) -> JournalEvent {
    JournalEvent { event_id: id.into(), action }
}

fn submit(id: &str, side: Side) -> JournalEvent {
    event(id, Action::Submit(OrderTerms {
        order_id: id.into(), asset: "BTC".into(), side, lots: 3, limit_price: 100, max_fee: 10,
    }))
}

fn fixture() -> PaperLedger {
    let mut ledger = PaperLedger::new(config()).unwrap();
    ledger.apply(submit("buy", Side::Buy)).unwrap();
    ledger.apply(event("fill-buy", Action::Fill {
        order_id: "buy".into(), lots: 3, price: 90, fee: 3,
    })).unwrap();
    while ledger.journal().len() < SEGMENT_EVENTS - 1 {
        let id = format!("halt-{}", ledger.journal().len());
        ledger.apply(event(&id, Action::HaltBuys)).unwrap();
    }
    ledger.apply(submit("sell", Side::Sell)).unwrap();
    ledger.apply(event("fill-sell", Action::Fill {
        order_id: "sell".into(), lots: 3, price: 100, fee: 2,
    })).unwrap();
    while ledger.journal().len() < SEGMENT_EVENTS * 2 + 2 {
        let id = format!("halt-{}", ledger.journal().len());
        ledger.apply(event(&id, Action::HaltBuys)).unwrap();
    }
    ledger
}

async fn setup(dir: &TempDir) -> (PaperStore, JournalCheckpoint) {
    let store = PaperStore::persist_replay(&dir.0.join("source.sqlite"), "account", fixture()).await.unwrap();
    let checkpoint = store.checkpoint().await.unwrap();
    (store, checkpoint)
}

#[tokio::test]
async fn exact_segments_restore_full_economics_and_old_hashes() {
    let dir = TempDir::new();
    let (source, checkpoint) = setup(&dir).await;
    let archive = dir.0.join("archive");
    let original = source.audit().await.unwrap();
    let receipt = source.export_segmented_backup(&archive, &checkpoint).await.unwrap();
    assert_eq!(receipt.segments, 3);
    assert_eq!(receipt.checkpoint, checkpoint);
    assert_eq!(PaperStore::verify_segmented_backup(&archive, &config(), &checkpoint).unwrap(), receipt);
    let (restored, restored_receipt) = PaperStore::restore_segmented_backup(
        &dir.0.join("restored.sqlite"), &archive, &config(), &checkpoint,
    ).await.unwrap();
    assert_eq!(restored_receipt, receipt);
    assert_eq!(restored.audit().await.unwrap(), original);
    assert_eq!(restored.export_backup().await.unwrap().bytes, source.export_backup().await.unwrap().bytes);
    assert_eq!(original.account.cash, 1025);
    assert!(original.account.buys_halted);
    assert!(original.account.holdings.is_empty());
    assert_eq!(original.account.orders.len(), 2);
    restored.close().await;
    source.close().await;
}

#[tokio::test]
async fn stale_or_wrong_checkpoint_and_existing_paths_are_refused() {
    let dir = TempDir::new();
    let (source, checkpoint) = setup(&dir).await;
    let mut bad = checkpoint.clone();
    bad.head.hash = "0".repeat(64);
    let archive = dir.0.join("archive");
    assert!(source.export_segmented_backup(&archive, &bad).await.is_err());
    assert!(!archive.exists());
    source.export_segmented_backup(&archive, &checkpoint).await.unwrap();
    let manifest = fs::read(archive.join("manifest.json")).unwrap();
    assert!(source.export_segmented_backup(&archive, &checkpoint).await.is_err());
    assert_eq!(fs::read(archive.join("manifest.json")).unwrap(), manifest);
    assert!(PaperStore::verify_segmented_backup(&archive, &config(), &bad).is_err());
    let mut other_config = config();
    other_config.initial_cash += 1;
    assert!(PaperStore::verify_segmented_backup(&archive, &other_config, &checkpoint).is_err());
    let old_path = dir.0.join("existing.sqlite");
    fs::write(&old_path, b"preserve").unwrap();
    assert!(PaperStore::restore_segmented_backup(&old_path, &archive, &config(), &checkpoint).await.is_err());
    assert_eq!(fs::read(&old_path).unwrap(), b"preserve");
    source.close().await;
}

#[tokio::test]
async fn missing_changed_reordered_or_extra_members_never_create_a_restore() {
    let dir = TempDir::new();
    let (source, checkpoint) = setup(&dir).await;
    let archive = dir.0.join("archive");
    source.export_segmented_backup(&archive, &checkpoint).await.unwrap();
    let first = archive.join("segment-000001.json");
    let second = archive.join("segment-000002.json");
    let original = fs::read(&second).unwrap();
    let destination = dir.0.join("candidate.sqlite");
    fs::remove_file(&second).unwrap();
    assert!(PaperStore::restore_segmented_backup(&destination, &archive, &config(), &checkpoint).await.is_err());
    assert!(!destination.exists());
    fs::write(&second, fs::read(&first).unwrap()).unwrap();
    assert!(PaperStore::restore_segmented_backup(&destination, &archive, &config(), &checkpoint).await.is_err());
    assert!(!destination.exists());
    let mut altered = original.clone();
    altered.push(b' ');
    fs::write(&second, altered).unwrap();
    assert!(PaperStore::restore_segmented_backup(&destination, &archive, &config(), &checkpoint).await.is_err());
    assert!(!destination.exists());
    fs::write(&second, original).unwrap();
    fs::write(archive.join("unexpected"), b"extra").unwrap();
    assert!(PaperStore::verify_segmented_backup(&archive, &config(), &checkpoint).is_err());
    fs::remove_file(archive.join("unexpected")).unwrap();
    assert!(PaperStore::verify_segmented_backup(&archive, &config(), &checkpoint).is_ok());
    source.close().await;
}

#[tokio::test]
async fn empty_journal_has_only_genesis_manifest() {
    let dir = TempDir::new();
    let store = PaperStore::create(&dir.0.join("empty.sqlite"), "empty", config()).await.unwrap();
    let checkpoint = store.checkpoint().await.unwrap();
    let archive = dir.0.join("archive");
    let receipt = store.export_segmented_backup(&archive, &checkpoint).await.unwrap();
    assert_eq!(receipt.segments, 0);
    assert_eq!(fs::read_dir(&archive).unwrap().count(), 1);
    let (restored, _) = PaperStore::restore_segmented_backup(
        &dir.0.join("restored.sqlite"), &archive, &config(), &checkpoint,
    ).await.unwrap();
    assert_eq!(restored.audit().await.unwrap(), store.audit().await.unwrap());
    restored.close().await;
    store.close().await;
}

#[tokio::test]
async fn executable_segmented_export_verify_restore_uses_only_local_paths() {
    let dir = TempDir::new();
    let (source, checkpoint) = setup(&dir).await;
    source.close().await;
    let anchor = dir.0.join("anchor.json");
    fs::write(&anchor, serde_json::to_vec(&JournalTransferInput { config: config(), checkpoint: checkpoint.clone() }).unwrap()).unwrap();
    let archive = dir.0.join("archive");
    let run = |mode: &str, db: Option<&std::path::Path>| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_trading-server"));
        command.env_clear().arg("paper-journal").arg("--mode").arg(mode)
            .arg("--input").arg(&anchor).arg("--archive").arg(&archive);
        if let Some(db) = db { command.arg("--database").arg(db); }
        let result = command.output().unwrap();
        assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
        result.stdout
    };
    let exported = run("export", Some(&dir.0.join("source.sqlite")));
    assert_eq!(run("verify", None), exported);
    let destination = dir.0.join("candidate.sqlite");
    assert_eq!(run("restore", Some(&destination)), exported);
    let store = PaperStore::open_with_checkpoint(&destination, "account", config(), checkpoint).await.unwrap();
    assert_eq!(store.audit().await.unwrap().account, fixture().snapshot().unwrap());
    store.close().await;
}
