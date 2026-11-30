use trading_server::core::paper_sim::{
    self, ArchiveResearchInput, ReplayInput, WalkForwardConfig,
};

fn dataset(count: usize) -> ArchiveResearchInput {
    let mut scenario: ReplayInput = serde_json::from_str(include_str!("../config/paper_replay_example.json")).unwrap();
    let original = scenario.bars.clone();
    scenario.bars = (0..count).map(|i| {
        let mut bar = original[i % original.len()].clone();
        bar.open_ms = (i as u64 + 1) * 60_000;
        bar
    }).collect();
    ArchiveResearchInput {
        version: 1, source: "synthetic-fixture-v1".into(), source_id: "a".repeat(64),
        archive_head_sha256: "b".repeat(64), range_end_sha256: "c".repeat(64), scenario,
    }
}

fn config() -> WalkForwardConfig {
    WalkForwardConfig { train_bars: 60, test_bars: 20, min_train_fills: 1, max_train_drawdown_bps: 10_000 }
}

#[test]
fn longer_history_preserves_nonoverlap_and_original_per_window_semantics() {
    let input = dataset(700);
    let report = paper_sim::archive_research(&input, config()).unwrap();
    assert_eq!(report.input_bar_count, 700);
    assert_eq!(report.research.folds.len(), 31);
    assert_eq!(report.research.unused_trailing_bars, 18);
    assert_eq!(report.market_regimes.len(), 31);
    assert!(!report.live_orders_enabled);
    assert_eq!(report.research.evaluated_folds + report.research.skipped_folds, 31);
    assert_eq!(report.negative_test_folds + report.flat_test_folds + report.research.positive_test_folds,
        report.research.evaluated_folds);
    assert_eq!(report.selection_counts.values().sum::<usize>(), report.research.evaluated_folds);
    for pair in report.research.folds.windows(2) {
        assert_eq!(pair[0].test_end_ms + 1, pair[1].test_start_ms);
    }
    let mut small = input.scenario.clone();
    small.bars.truncate(82);
    assert_eq!(report.research.folds[0], paper_sim::walk_forward(&small, config()).unwrap().folds[0]);
    assert!(paper_sim::walk_forward(&input.scenario, config()).is_err());
    assert_eq!(paper_sim::archive_research(&input, config()).unwrap(), report);
}

#[test]
fn future_test_data_changes_evidence_not_prior_candidate_selection() {
    let mut input = dataset(300);
    let first = paper_sim::archive_research(&input, config()).unwrap();
    for bar in &mut input.scenario.bars[62..82] {
        bar.open = "150".into(); bar.high = "160".into();
        bar.low = "140".into(); bar.close = "155".into();
    }
    let second = paper_sim::archive_research(&input, config()).unwrap();
    assert_ne!(first.research_sha256, second.research_sha256);
    assert_eq!(first.research.folds[0].training_candidates, second.research.folds[0].training_candidates);
    assert_eq!(first.research.folds[0].selected_strategy, second.research.folds[0].selected_strategy);
    assert_eq!(second.market_regimes[0].realized_market_direction, "up");
}

#[test]
fn invalid_provenance_windows_and_unscored_tail_fail_closed() {
    let mut input = dataset(300);
    input.range_end_sha256 = "invalid".into();
    assert!(paper_sim::archive_research(&input, config()).is_err());
    input.range_end_sha256 = "c".repeat(64);
    assert!(paper_sim::archive_research(&input, WalkForwardConfig {train_bars: 240,..config()}).is_err());
    assert!(paper_sim::archive_research(&input, WalkForwardConfig {test_bars: 239,..config()}).is_err());
    input.scenario.bars.last_mut().unwrap().open = "0".into();
    assert!(paper_sim::archive_research(&input, config()).is_err());
}

#[test]
fn large_archive_caps_are_explicit_and_no_candidate_means_no_return() {
    let input = dataset(600);
    let report = paper_sim::archive_research(&input, WalkForwardConfig {
        train_bars: 2, test_bars: 2, min_train_fills: 2, max_train_drawdown_bps: 0,
    });
    assert!(report.is_err()); // >256 folds
    let input = dataset(80);
    let report = paper_sim::archive_research(&input, WalkForwardConfig {
        train_bars: 4, test_bars: 4, min_train_fills: 4, max_train_drawdown_bps: 0,
    }).unwrap();
    assert_eq!(report.research.evaluated_folds, 0);
    assert_eq!(report.median_test_return_bps, None);
    assert_eq!(report.worst_test_return_bps, None);
}

#[tokio::test]
async fn daily_file_provenance_is_research_only_and_cannot_initialize_forward_accounts() {
    use trading_server::core::paper_sim::{ForwardInput, ForwardMode};
    let mut input = dataset(300);
    input.source = "binance-spot-daily-file-v1".into();
    let report = paper_sim::archive_research(&input, config()).unwrap();
    assert_eq!(report.source, input.source);
    assert!(!report.live_orders_enabled);
    let forward = ForwardInput {
        version: 1, source: input.source, source_id: input.source_id,
        archive_head_sha256: input.archive_head_sha256, trusted_checkpoints: vec![],
        scenario: input.scenario,
    };
    let directory = std::env::temp_dir().join(format!("daily-file-forward-refused-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&directory).unwrap();
    let result = paper_sim::forward(&forward, &directory, ForwardMode::Initialize).await;
    let empty = std::fs::read_dir(&directory).unwrap().next().is_none();
    std::fs::remove_dir(&directory).unwrap();
    assert!(result.is_err());
    assert!(empty);
}
