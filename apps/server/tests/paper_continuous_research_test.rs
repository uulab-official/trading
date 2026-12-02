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

#[test]
fn reference_is_separate_and_uses_same_delayed_partial_fill_rules() {
    let input = fixture();
    let ordinary = paper_sim::continuous_research(&input).unwrap();
    assert!(ordinary.fixed_entry_reference.is_none());
    let report = paper_sim::continuous_research_with_reference(&input).unwrap();
    assert_eq!(report.replay, ordinary.replay);
    let reference = report.fixed_entry_reference.unwrap();
    assert_eq!(reference.id, "fixed-entry-reference");
    assert_eq!(reference.buy_signals, 1);
    assert_eq!(reference.sell_signals, 0);
    assert_eq!(reference.attempts.len(), 1);
    assert_eq!(reference.attempts[0].signal_ms, 239_999);
    assert_eq!(reference.attempts[0].execution_ms, Some(240_000));
    assert_eq!(reference.attempts[0].filled_lots, 3);
    assert_eq!(reference.remaining_lots, 3);
    assert_eq!(reference.final_cash_atoms, 9636);
    assert_eq!(reference.final_equity_atoms, 9936);
    assert_eq!(reference.fees_atoms, 4);
    assert_eq!(reference.realized_pnl_atoms, 0);
}

#[test]
fn reference_does_not_retry_a_failed_entry() {
    let mut input = fixture();
    input.scenario.bars[2].volume = "0".into();
    let reference = paper_sim::continuous_research_with_reference(&input)
        .unwrap().fixed_entry_reference.unwrap();
    assert_eq!(reference.buy_signals, 1);
    assert_eq!(reference.attempts.len(), 1);
    assert_eq!(reference.fills, 0);
    assert_eq!(reference.remaining_lots, 0);
    assert_eq!(reference.final_equity_atoms, input.scenario.account.initial_cash);
}

#[test]
fn reference_obeys_risk_and_refuses_a_reserved_id_collision() {
    let mut input = fixture();
    input.scenario.risk.max_asset_exposure_bps = 10;
    let reference = paper_sim::continuous_research_with_reference(&input)
        .unwrap().fixed_entry_reference.unwrap();
    assert_eq!(reference.fills, 0);
    assert_eq!(reference.remaining_lots, 0);
    input.scenario.strategies[0].id = "FIXED-ENTRY-REFERENCE".into();
    assert!(paper_sim::continuous_research_with_reference(&input).is_err());
    // The reference is not a deserializable candidate in the ordinary grid.
    assert!(serde_json::from_str::<paper_sim::StrategyKind>(
        r#"{"kind":"fixed_entry_reference"}"#
    ).is_err());
}
