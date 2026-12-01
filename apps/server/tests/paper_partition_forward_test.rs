use std::{fs, path::PathBuf};
use trading_server::core::{
    paper_sim::{self, ForwardInput, ForwardMode, ForwardStorage, ForwardStream, ReplayBar, MAX_FORWARD_BARS, MAX_PARTITION_FORWARD_BARS},
    paper_store::{partitioned::{migrate_v1, PartitionedPaperStore, MAX_PARTITION_EVENTS}, SEGMENT_EVENTS},
};
use uuid::Uuid;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("forward-partition-{}", Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

fn input() -> ForwardInput {
    serde_json::from_str(include_str!("../config/paper_forward_example.json")).unwrap()
}
fn prefix(input: &ForwardInput, count: usize) -> ForwardInput {
    let mut result = input.clone();
    result.scenario.bars.truncate(count);
    result
}
fn extend(input: &mut ForwardInput, count: usize) {
    while input.scenario.bars.len() < count {
        let open_ms = input.scenario.bars.last().unwrap().open_ms + 60_000;
        input.scenario.bars.push(ReplayBar {
            open_ms, open: "100".into(), high: "100".into(), low: "100".into(),
            close: "100".into(), volume: "20".into(),
        });
    }
}

#[tokio::test]
async fn partition_stream_and_exact_audit_match_legacy_economic_history_across_seals() {
    let dir = TempDir::new();
    let reference = TempDir::new();
    let mut data = input();
    extend(&mut data, 900);
    let initial = prefix(&data, 3);
    let (mut stream, mut previous) = ForwardStream::start_with_storage(
        &initial, &dir.0, true, ForwardStorage::Partitioned,
    ).await.unwrap();
    for count in [4, 350, 700, 900] {
        let mut current = prefix(&data, count);
        current.archive_head_sha256 = format!("{count:064x}");
        current.trusted_checkpoints = previous.accounts.iter().map(|a|a.checkpoint.clone()).collect();
        previous = stream.advance(&current).await.unwrap();
    }
    data.archive_head_sha256 = previous.archive_head_sha256.clone();
    data.trusted_checkpoints = previous.accounts.iter().map(|a|a.checkpoint.clone()).collect();
    assert_eq!(stream.advance(&data).await.unwrap(), previous);
    stream.close().await;
    let verified = paper_sim::forward_with_storage(&data,&dir.0,ForwardMode::Audit,ForwardStorage::Partitioned)
        .await.unwrap();
    assert_eq!(verified, previous);
    assert_eq!(verified.max_bar_count, MAX_PARTITION_FORWARD_BARS);
    assert_eq!(verified.max_event_count, MAX_PARTITION_EVENTS);
    let mut independent=data.clone();
    independent.trusted_checkpoints.clear();
    let v1=paper_sim::forward(&independent,&reference.0,ForwardMode::Initialize).await.unwrap();
    assert_eq!(verified.session_sha256,v1.session_sha256);
    assert_eq!(verified.replay,v1.replay);
    for (a,b) in verified.accounts.iter().zip(&v1.accounts) {
        assert_eq!(a.checkpoint,b.checkpoint);
        let state=PartitionedPaperStore::verify(
            &dir.0.join(format!("forward-{}.partition",a.strategy_id)),&data.scenario.account,&a.checkpoint
        ).await.unwrap();
        assert!(state.receipt.sealed_segments>=2);
        assert!(state.receipt.active_tail_events<SEGMENT_EVENTS);
    }
    let (stream,reopened)=ForwardStream::start_with_storage(&data,&dir.0,false,ForwardStorage::Partitioned)
        .await.unwrap();
    assert_eq!(reopened,verified);
    stream.close().await;
}

#[tokio::test]
async fn exact_v1_migration_continues_without_resetting_or_mutating_old_database() {
    let source=TempDir::new();
    let target=TempDir::new();
    let mut data=input();
    let short=prefix(&data,4);
    let old=paper_sim::forward(&short,&source.0,ForwardMode::Initialize).await.unwrap();
    for a in &old.accounts {
        migrate_v1(
            &source.0.join(format!("forward-{}.sqlite",a.strategy_id)),
            &target.0.join(format!("forward-{}.partition",a.strategy_id)),
            &short.scenario.account,&a.checkpoint,
        ).await.unwrap();
    }
    data.trusted_checkpoints=old.accounts.iter().map(|a|a.checkpoint.clone()).collect();
    let advanced=paper_sim::forward_with_storage(&data,&target.0,ForwardMode::Advance,ForwardStorage::Partitioned)
        .await.unwrap();
    assert_eq!(advanced.session_sha256,old.session_sha256);
    assert_eq!(paper_sim::forward(&short,&source.0,ForwardMode::Audit).await.unwrap(),old);
    let reference=paper_sim::forward(&data,&source.0,ForwardMode::Advance).await.unwrap();
    assert_eq!(reference.replay,advanced.replay);
    for (a,b) in reference.accounts.iter().zip(&advanced.accounts) {assert_eq!(a.checkpoint,b.checkpoint);}
}

#[tokio::test]
async fn partition_preflight_rejects_changed_history_or_mixed_backend_before_writing() {
    let dir=TempDir::new();
    let data=input();
    let short=prefix(&data,3);
    let old=paper_sim::forward_with_storage(&short,&dir.0,ForwardMode::Initialize,ForwardStorage::Partitioned)
        .await.unwrap();
    let mut changed=data.clone();
    changed.scenario.bars[0].volume="19".into();
    assert!(paper_sim::forward_with_storage(&changed,&dir.0,ForwardMode::Advance,ForwardStorage::Partitioned).await.is_err());
    assert!(paper_sim::forward(&data,&dir.0,ForwardMode::Advance).await.is_err());
    let alternate=dir.0.join("forward-ma.sqlite");
    fs::write(&alternate,b"unexpected copy").unwrap();
    assert!(paper_sim::forward_with_storage(&data,&dir.0,ForwardMode::Advance,ForwardStorage::Partitioned).await.is_err());
    fs::remove_file(alternate).unwrap();
    assert_eq!(paper_sim::forward_with_storage(&short,&dir.0,ForwardMode::Audit,ForwardStorage::Partitioned).await.unwrap(),old);
}

#[tokio::test]
async fn complete_bar_prefix_survives_interrupted_partition_extension() {
    let dir=TempDir::new();
    let reference=TempDir::new();
    let mut data=input();
    data.scenario.strategies.truncate(1);
    extend(&mut data,900);
    let short=prefix(&data,350);
    let old=paper_sim::forward_with_storage(&short,&dir.0,ForwardMode::Initialize,ForwardStorage::Partitioned)
        .await.unwrap();
    let newer=prefix(&data,700);
    let staged=paper_sim::forward_with_storage(&newer,&dir.0,ForwardMode::Advance,ForwardStorage::Partitioned)
        .await.unwrap();
    // Simulate the persisted complete prefix being ahead of the last reported
    // supervisor checkpoint after an ambiguous response.
    data.trusted_checkpoints=old.accounts.iter().map(|a|a.checkpoint.clone()).collect();
    let result=paper_sim::forward_with_storage(&data,&dir.0,ForwardMode::Advance,ForwardStorage::Partitioned)
        .await.unwrap();
    assert!(result.accounts[0].checkpoint.head.sequence>staged.accounts[0].checkpoint.head.sequence);
    data.trusted_checkpoints.clear();
    assert_eq!(result,paper_sim::forward_with_storage(&data,&reference.0,ForwardMode::Initialize,ForwardStorage::Partitioned).await.unwrap());
}

#[tokio::test]
async fn partition_forward_can_cross_original_bar_cap_without_rotating_account() {
    let dir=TempDir::new();
    let mut data=input();
    data.scenario.strategies.truncate(1);
    extend(&mut data,MAX_FORWARD_BARS+1);
    let short=prefix(&data,3);
    let (mut stream,old)=ForwardStream::start_with_storage(&short,&dir.0,true,ForwardStorage::Partitioned)
        .await.unwrap();
    data.trusted_checkpoints=old.accounts.iter().map(|a|a.checkpoint.clone()).collect();
    let new=stream.advance(&data).await.unwrap();
    assert_eq!(new.session_sha256,old.session_sha256);
    assert_eq!(new.input_bar_count,MAX_FORWARD_BARS+1);
    assert!(new.accounts[0].checkpoint.head.sequence>old.accounts[0].checkpoint.head.sequence);
    stream.close().await;
    assert_eq!(paper_sim::forward_with_storage(&data,&dir.0,ForwardMode::Audit,ForwardStorage::Partitioned).await.unwrap(),new);
}
