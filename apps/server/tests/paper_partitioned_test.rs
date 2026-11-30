use sha2::{Digest, Sha256};
use std::{fs, path::{Path, PathBuf}, process::Command};
use trading_server::core::{
    paper_ledger::{Action, ApplyOutcome, JournalEvent, LedgerError, OrderTerms, PaperConfig, PaperLedger, Side, Status},
    paper_store::{JournalCheckpoint, JournalTransferInput, PaperStore, MAX_EVENTS, SEGMENT_EVENTS,
        partitioned::{migrate_v1, PartitionedPaperStore, MAX_PARTITION_EVENTS}},
};
use uuid::Uuid;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("paper-partition-{}", Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

fn config() -> PaperConfig {
    PaperConfig { quote_asset:"USDT".into(), initial_cash:1000,max_order_cost:1000,
        max_asset_cost:1000,max_assets:2,max_realized_loss:100 }
}
fn event(id:&str,action:Action)->JournalEvent {
    JournalEvent{event_id:id.into(),action}
}
fn submit(id:&str,side:Side)->JournalEvent {
    event(id,Action::Submit(OrderTerms{order_id:id.into(),asset:"BTC".into(),
        side,lots:3,limit_price:100,max_fee:10}))
}
fn fixture()->Vec<JournalEvent> {
    let mut events=vec![submit("buy",Side::Buy),event("fill-buy",Action::Fill{
        order_id:"buy".into(),lots:3,price:90,fee:3})];
    while events.len()<SEGMENT_EVENTS-1 {
        events.push(event(&format!("halt-{}",events.len()),Action::HaltBuys));
    }
    events.push(submit("sell",Side::Sell));
    events.push(event("fill-sell",Action::Fill{
        order_id:"sell".into(),lots:3,price:100,fee:2}));
    events
}
fn orphan_path(directory:&Path,events:&[JournalEvent])->(PathBuf,Vec<u8>) {
    let bytes=serde_json::to_vec(&events[..SEGMENT_EVENTS]).unwrap();
    let hash=hex::encode(Sha256::digest(&bytes));
    (directory.join("segments").join(format!("segment-{:012}-{hash}.json",1)),bytes)
}

#[tokio::test]
async fn seal_boundary_preserves_order_state_and_exact_v1_history() {
    let dir=TempDir::new();
    let root=dir.0.join("journal");
    let events=fixture();
    let mut writer=PartitionedPaperStore::create(&root,"account",config()).await.unwrap();
    let genesis=writer.checked_state().await.unwrap().receipt.checkpoint;
    let first=writer.append(&genesis,&events[..SEGMENT_EVENTS-1]).await.unwrap();
    assert_eq!(writer.checked_state().await.unwrap().receipt.active_tail_events,SEGMENT_EVENTS-1);
    let second=writer.append(&first.current_head,&events[SEGMENT_EVENTS-1..]).await.unwrap();
    let state=writer.checked_state().await.unwrap();
    assert_eq!(state.receipt.sealed_segments,1);
    assert_eq!(state.receipt.active_tail_events,1);
    assert_eq!(state.account.cash,1025);
    assert_eq!(state.account.orders["sell"].status,Status::Filled);
    assert!(state.account.buys_halted);
    let duplicate=writer.append(&genesis,&events[..SEGMENT_EVENTS-1]).await.unwrap();
    assert_eq!(duplicate.outcome,ApplyOutcome::Duplicate);
    assert_eq!(duplicate.batch_end,first.batch_end);
    assert_eq!(duplicate.current_head,second.current_head);
    assert_eq!(writer.append(&first.current_head,&events[SEGMENT_EVENTS-1..]).await.unwrap().outcome,ApplyOutcome::Duplicate);
    writer.close().await;
    let original=PaperStore::persist_replay(&dir.0.join("v1.sqlite"),"account",
        PaperLedger::replay(config(),events).unwrap()).await.unwrap();
    let old=original.audit().await.unwrap();
    assert_eq!(old.head,state.receipt.checkpoint.head);
    assert_eq!(old.account,state.account);
    let verified=PartitionedPaperStore::verify(&root,&config(),&state.receipt.checkpoint).await.unwrap();
    assert_eq!(verified,state);
    let mut reopened=PartitionedPaperStore::open(&root,config(),genesis).await.unwrap();
    assert_eq!(reopened.checked_state().await.unwrap(),state);
    reopened.close().await;
    original.close().await;
}

#[tokio::test]
async fn conflicting_publication_rolls_back_catalog_and_exact_orphan_can_be_reused() {
    let dir=TempDir::new();
    let root=dir.0.join("journal");
    let events=fixture();
    let mut writer=PartitionedPaperStore::create(&root,"account",config()).await.unwrap();
    let genesis=writer.checked_state().await.unwrap().receipt.checkpoint;
    let before=writer.append(&genesis,&events[..SEGMENT_EVENTS-1]).await.unwrap().current_head;
    let (path,bytes)=orphan_path(&root,&events);
    fs::write(&path,b"conflicting orphan").unwrap();
    assert!(writer.append(&before,&events[SEGMENT_EVENTS-1..]).await.is_err());
    assert!(writer.checked_state().await.is_err());
    writer.close().await;
    let verified=PartitionedPaperStore::verify(&root,&config(),&before).await.unwrap();
    assert_eq!(verified.receipt.sealed_segments,0);
    assert_eq!(verified.receipt.active_tail_events,SEGMENT_EVENTS-1);
    // Explicit operator cleanup of an uncommitted file; never automatic.
    fs::remove_file(&path).unwrap();
    fs::write(&path,&bytes).unwrap();
    let mut reopened=PartitionedPaperStore::open(&root,config(),before.clone()).await.unwrap();
    let next=reopened.append(&before,&events[SEGMENT_EVENTS-1..]).await.unwrap();
    assert_eq!(fs::read(&path).unwrap(),bytes);
    reopened.close().await;
    assert_eq!(PartitionedPaperStore::verify(&root,&config(),&next.current_head).await.unwrap().receipt.sealed_segments,1);
}

#[tokio::test]
async fn sealed_file_mutation_and_external_catalog_commit_invalidate_cache() {
    let dir=TempDir::new();
    let root=dir.0.join("journal");
    let events=fixture();
    let mut first=PartitionedPaperStore::create(&root,"account",config()).await.unwrap();
    let genesis=first.checked_state().await.unwrap().receipt.checkpoint;
    let one=first.append(&genesis,&events[..SEGMENT_EVENTS]).await.unwrap().current_head;
    let mut other=PartitionedPaperStore::open(&root,config(),one.clone()).await.unwrap();
    let two=other.append(&one,&events[SEGMENT_EVENTS..]).await.unwrap().current_head;
    other.close().await;
    assert!(first.checked_state().await.is_err());
    first.close().await;
    let mut writer=PartitionedPaperStore::open(&root,config(),two.clone()).await.unwrap();
    let (segment,mut bytes)=orphan_path(&root,&events);
    bytes.push(b' ');
    fs::write(segment,bytes).unwrap();
    assert!(writer.checked_state().await.is_err());
    writer.close().await;
    assert!(PartitionedPaperStore::verify(&root,&config(),&two).await.is_err());
    assert!(PartitionedPaperStore::open(&root,config(),two).await.is_err());
}

#[tokio::test]
async fn rejected_batch_and_stale_partial_retry_never_change_economics() {
    let dir=TempDir::new();
    let root=dir.0.join("journal");
    let mut writer=PartitionedPaperStore::create(&root,"account",config()).await.unwrap();
    let original=writer.checked_state().await.unwrap();
    let invalid=event("overfill",Action::Fill{order_id:"buy".into(),lots:4,price:90,fee:0});
    let err=writer.append(&original.receipt.checkpoint,&[submit("buy",Side::Buy),invalid]).await.unwrap_err();
    assert_eq!(err.downcast_ref::<LedgerError>(),Some(&LedgerError::FillOutsideTerms));
    writer.close().await;
    assert_eq!(PartitionedPaperStore::verify(&root,&config(),&original.receipt.checkpoint).await.unwrap(),original);
    let mut writer=PartitionedPaperStore::open(&root,config(),original.receipt.checkpoint.clone()).await.unwrap();
    let buy=submit("buy",Side::Buy);
    let current=writer.append(&original.receipt.checkpoint,&[buy.clone()]).await.unwrap().current_head;
    assert!(writer.append(&original.receipt.checkpoint,&[buy,event("halt",Action::HaltBuys)]).await.is_err());
    writer.close().await;
    assert!(PartitionedPaperStore::verify(&root,&config(),&original.receipt.checkpoint).await.is_err());
    let verified=PartitionedPaperStore::verify(&root,&config(),&current).await.unwrap();
    assert_eq!(verified.account.reserved_cash,310);
}

#[tokio::test]
async fn migrate_exact_source_never_overwrites_or_changes_original() {
    let dir=TempDir::new();
    let source=dir.0.join("source.sqlite");
    let store=PaperStore::persist_replay(&source,"account",
        PaperLedger::replay(config(),fixture()).unwrap()).await.unwrap();
    let before=store.audit().await.unwrap();
    let anchor=store.checkpoint().await.unwrap();
    store.close().await;
    let mut wrong=anchor.clone();
    wrong.head.hash="0".repeat(64);
    let target=dir.0.join("partition");
    assert!(migrate_v1(&source,&target,&config(),&wrong).await.is_err());
    assert!(!target.exists());
    let result=migrate_v1(&source,&target,&config(),&anchor).await.unwrap();
    assert_eq!(result.receipt.checkpoint,anchor);
    assert_eq!(result.account,before.account);
    assert!(migrate_v1(&source,&target,&config(),&anchor).await.is_err());
    let store=PaperStore::open_read_only_with_checkpoint(&source,"account",config(),anchor.clone()).await.unwrap();
    assert_eq!(store.audit().await.unwrap(),before);
    store.close().await;
}

#[tokio::test]
async fn partitioned_store_crosses_old_active_journal_cap_with_bounded_sql_tail() {
    let dir=TempDir::new();
    let root=dir.0.join("long");
    let mut writer=PartitionedPaperStore::create(&root,"long",config()).await.unwrap();
    let mut head=writer.checked_state().await.unwrap().receipt.checkpoint;
    let count=usize::try_from(MAX_EVENTS).unwrap()+1;
    assert!(MAX_PARTITION_EVENTS>MAX_EVENTS);
    for first in (0..count).step_by(SEGMENT_EVENTS) {
        let last=(first+SEGMENT_EVENTS).min(count);
        let events:Vec<_>=(first..last).map(|i|event(&format!("halt-{i}"),Action::HaltBuys)).collect();
        head=writer.append(&head,&events).await.unwrap().current_head;
    }
    let state=writer.checked_state().await.unwrap();
    assert_eq!(head.head.sequence,MAX_EVENTS+1);
    assert_eq!(state.receipt.sealed_segments,count/SEGMENT_EVENTS);
    assert_eq!(state.receipt.active_tail_events,1);
    assert_eq!(state.account.cash,1000);
    assert!(state.account.buys_halted);
    writer.close().await;
    assert_eq!(PartitionedPaperStore::verify(&root,&config(),&head).await.unwrap(),state);
}

#[tokio::test]
async fn local_migrate_and_verify_cli_returns_same_pinned_receipt() {
    let dir=TempDir::new();
    let source=dir.0.join("source.sqlite");
    let store=PaperStore::persist_replay(&source,"account",
        PaperLedger::replay(config(),fixture()).unwrap()).await.unwrap();
    let anchor:JournalCheckpoint=store.checkpoint().await.unwrap();
    store.close().await;
    let input=dir.0.join("input.json");
    fs::write(&input,serde_json::to_vec(&JournalTransferInput{config:config(),checkpoint:anchor}).unwrap()).unwrap();
    let root=dir.0.join("partition");
    let run=|mode:&str, database:bool|{
        let mut cmd=Command::new(env!("CARGO_BIN_EXE_trading-server"));
        cmd.env_clear().arg("paper-partition").arg("--mode").arg(mode)
            .arg("--input").arg(&input).arg("--directory").arg(&root);
        if database {cmd.arg("--database").arg(&source);}
        cmd.output().unwrap()
    };
    let migrated=run("migrate",true);
    assert!(migrated.status.success(),"{}",String::from_utf8_lossy(&migrated.stderr));
    let verified=run("verify",false);
    assert!(verified.status.success(),"{}",String::from_utf8_lossy(&verified.stderr));
    assert_eq!(migrated.stdout,verified.stdout);
}
