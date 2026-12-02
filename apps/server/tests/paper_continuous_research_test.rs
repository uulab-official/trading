use trading_server::core::paper_sim::{self, ArchiveResearchInput, ReplayInput};

fn fixture() -> ArchiveResearchInput {
    let scenario: ReplayInput =
        serde_json::from_str(include_str!("../config/paper_replay_example.json")).unwrap();
    ArchiveResearchInput {
        version: 1,
        source: "synthetic-fixture-v1".into(),
        source_id: "a".repeat(64),
        archive_head_sha256: "b".repeat(64),
        range_end_sha256: "c".repeat(64),
        scenario,
    }
}

#[test]
fn small_continuous_replay_matches_existing_engine() {
    let input = fixture();
    let report = paper_sim::continuous_research(&input).unwrap();
    assert!(!report.live_orders_enabled);
    assert!(!report.safe_to_submit);
    assert_eq!(report.replay, paper_sim::simulate(&input.scenario).unwrap());
    assert_eq!(report.archive_head_sha256, input.archive_head_sha256);
    assert_eq!(report, paper_sim::continuous_research(&input).unwrap());
}

#[test]
fn continuous_archive_can_exceed_short_replay_bound_but_remains_bounded() {
    let mut input = fixture();
    let template = input.scenario.bars.last().unwrap().clone();
    let start = template.open_ms;
    for i in 1..=250 {
        let mut bar = template.clone();
        bar.open_ms = start + i * 60_000;
        input.scenario.bars.push(bar);
    }
    assert!(paper_sim::simulate(&input.scenario).is_err());
    let report = paper_sim::continuous_research(&input).unwrap();
    assert_eq!(report.input_bar_count, input.scenario.bars.len());
    for result in report.replay.results {
        assert_eq!(
            result.equity_curve.len(),
            input.scenario.bars.len() - input.scenario.warmup_bars
        );
    }
    input.source = "untrusted-source".into();
    assert!(paper_sim::continuous_research(&input).is_err());
    input.source = "synthetic-fixture-v1".into();
    input.scenario.bars.resize(paper_sim::MAX_CONTINUOUS_RESEARCH_BARS + 1, template);
    assert!(paper_sim::continuous_research(&input).is_err());
}
