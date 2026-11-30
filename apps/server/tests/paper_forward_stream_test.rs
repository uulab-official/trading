use std::{io::Write, path::PathBuf, process::{Command, Stdio}};
use trading_server::core::{
    paper_sim::{self, AttemptStatus, ForwardInput, ForwardMode, ForwardStream, ReplayBar},
    paper_store::PaperStore,
};
use uuid::Uuid;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("paper-stream-{}", Uuid::new_v4()));
        std::fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
}

fn fixture() -> ForwardInput {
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
async fn staged_stream_matches_independent_full_reconstruction_and_pending_intent() {
    let dir = TempDir::new();
    let reference = TempDir::new();
    let mut input = fixture();
    extend(&mut input, 300);
    let short = prefix(&input, 3);
    let (mut stream, first) = ForwardStream::start(&short, &dir.0, true).await.unwrap();
    assert_eq!(first.replay.results[0].attempts[0].status, AttemptStatus::AwaitingNextBar);
    let mut previous = first;
    for count in [4, 9, 90, 300] {
        let mut current = prefix(&input, count);
        current.archive_head_sha256 = format!("{:064x}", count);
        current.trusted_checkpoints = previous.accounts.iter().map(|a| a.checkpoint.clone()).collect();
        let report = stream.advance(&current).await.unwrap();
        assert_eq!(report.input_bar_count, count);
        assert!(report.accounts.iter().zip(&previous.accounts)
            .all(|(a,b)| a.checkpoint.head.sequence > b.checkpoint.head.sequence));
        if count == 4 {
            assert_eq!(report.replay.results[0].attempts[0].filled_lots, 3);
        }
        previous = report;
    }
    input.archive_head_sha256 = format!("{:064x}", 300);
    input.trusted_checkpoints = previous.accounts.iter().map(|a| a.checkpoint.clone()).collect();
    assert_eq!(stream.advance(&input).await.unwrap(), previous);
    stream.close().await;
    assert_eq!(paper_sim::forward(&input, &dir.0, ForwardMode::Audit).await.unwrap(), previous);
    input.trusted_checkpoints.clear();
    assert_eq!(paper_sim::forward(&input, &reference.0, ForwardMode::Initialize).await.unwrap(), previous);
}

#[tokio::test]
async fn modified_old_warmup_and_bad_checkpoint_poison_stream_without_writing() {
    let dir = TempDir::new();
    let input = fixture();
    let short = prefix(&input, 3);
    let (mut stream, first) = ForwardStream::start(&short, &dir.0, true).await.unwrap();
    let mut changed = input.clone();
    changed.scenario.bars[0].volume = "19".into();
    assert!(stream.advance(&changed).await.is_err());
    assert!(stream.advance(&input).await.is_err());
    stream.close().await;
    assert_eq!(paper_sim::forward(&short, &dir.0, ForwardMode::Audit).await.unwrap(), first);
    let (mut stream, _) = ForwardStream::start(&short, &dir.0, false).await.unwrap();
    changed = input.clone();
    changed.trusted_checkpoints = first.accounts.iter().map(|a| a.checkpoint.clone()).collect();
    changed.trusted_checkpoints[0].head.hash = "0".repeat(64);
    assert!(stream.advance(&changed).await.is_err());
    stream.close().await;
    assert_eq!(paper_sim::forward(&short, &dir.0, ForwardMode::Audit).await.unwrap(), first);
}

#[tokio::test]
async fn another_account_writer_is_refused_before_advancing_other_accounts() {
    use trading_server::core::paper_ledger::{Action, JournalEvent};
    let dir = TempDir::new();
    let input = fixture();
    let short = prefix(&input, 3);
    let (mut stream, first) = ForwardStream::start(&short, &dir.0, true).await.unwrap();
    let second = &first.accounts[1].checkpoint;
    let other = PaperStore::open_with_checkpoint(
        &dir.0.join("forward-rsi.sqlite"), &second.ledger_id,
        input.scenario.account.clone(), second.clone(),
    ).await.unwrap();
    other.apply(JournalEvent { event_id: "external".into(), action: Action::HaltBuys }).await.unwrap();
    other.close().await;
    assert!(stream.advance(&input).await.is_err());
    stream.close().await;
    let first_head = &first.accounts[0].checkpoint;
    let unchanged = PaperStore::open_read_only(
        &dir.0.join("forward-ma.sqlite"), &first_head.ledger_id,
        input.scenario.account.clone(),
    ).await.unwrap();
    assert_eq!(&unchanged.checkpoint().await.unwrap(), first_head);
    unchanged.close().await;
}

#[test]
fn cli_ndjson_emits_one_report_per_request_and_reopens_for_audit() {
    let dir = TempDir::new();
    let input = fixture();
    let short = prefix(&input, 3);
    let mut child = Command::new(env!("CARGO_BIN_EXE_trading-server")).env_clear()
        .arg("paper-forward-stream").arg("--output-dir").arg(&dir.0).arg("--initialize")
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().unwrap();
    {
        let mut stdin = child.stdin.take().unwrap();
        for scenario in [&short, &input, &input] {
            serde_json::to_writer(&mut stdin, scenario).unwrap();
            stdin.write_all(b"\n").unwrap();
        }
    }
    let result = child.wait_with_output().unwrap();
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    let lines: Vec<serde_json::Value> = String::from_utf8(result.stdout).unwrap().lines()
        .map(|line| serde_json::from_str(line).unwrap()).collect();
    assert_eq!(lines.len(), 3);
    assert_eq!(lines[0]["input_bar_count"], 3);
    assert_eq!(lines[1]["input_bar_count"], input.scenario.bars.len());
    assert_eq!(lines[1], lines[2]);
}

/// At least fourteen days of one-minute bars, with one existing account.
/// The synthetic clock advances only in input; this is not actual uptime.
#[tokio::test]
async fn fourteen_day_minute_session_preserves_history_across_old_limits_and_restart() {
    let dir = TempDir::new();
    let mut input = fixture();
    input.scenario.strategies.truncate(1);
    // No loss-making synthetic trades after the fixture. This tests journal
    // capacity and seal continuity, not profitable strategy behavior.
    extend(&mut input, 20_163);
    let first_input = prefix(&input, 3);
    let (mut stream, first) = ForwardStream::start(&first_input, &dir.0, true).await.unwrap();
    let mut last = first;
    for count in [2048, 6000, 12_000, 20_163] {
        let mut current = prefix(&input, count);
        current.archive_head_sha256 = format!("{:064x}", count);
        current.trusted_checkpoints = last.accounts.iter().map(|account| account.checkpoint.clone()).collect();
        let next = stream.advance(&current).await.unwrap();
        assert_eq!(next.session_sha256, last.session_sha256);
        assert_eq!(next.input_bar_count, count);
        assert!(next.accounts[0].checkpoint.head.sequence > last.accounts[0].checkpoint.head.sequence);
        last = next;
    }
    assert!(last.accounts[0].checkpoint.head.sequence > 16_384);
    assert_eq!(last.max_bar_count, 24_576);
    assert_eq!(last.max_event_count, 196_608);
    stream.close().await;
    input.archive_head_sha256 = last.archive_head_sha256.clone();
    input.trusted_checkpoints = last.accounts.iter().map(|account| account.checkpoint.clone()).collect();
    assert_eq!(paper_sim::forward(&input, &dir.0, ForwardMode::Audit).await.unwrap(), last);
    let (stream, reopened) = ForwardStream::start(&input, &dir.0, false).await.unwrap();
    assert_eq!(reopened, last);
    stream.close().await;
}
