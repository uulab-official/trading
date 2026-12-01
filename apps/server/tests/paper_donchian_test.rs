use trading_server::core::paper_sim::{self, ReplayInput, StrategyKind, StrategySpec};

fn input() -> ReplayInput {
    let mut source: ReplayInput =
        serde_json::from_str(include_str!("../config/paper_replay_example.json")).unwrap();
    source.strategies = vec![StrategySpec {
        id: "channel".into(),
        strategy: StrategyKind::DonchianBreakout { entry_period: 2, exit_period: 2 },
    }];
    source
}

#[test]
fn uses_prior_channel_and_delays_all_fills_to_later_open() {
    let scenario = input();
    let report = paper_sim::simulate(&scenario).unwrap();
    let result = &report.results[0];
    let filled: Vec<_> = result.attempts.iter().filter(|a| a.filled_lots > 0).collect();
    assert_eq!(filled.len(), 3);
    assert_eq!(filled[0].signal_ms, 239_999);
    assert_eq!(filled[0].execution_ms, Some(240_000));
    assert_eq!(filled[1].signal_ms, 359_999);
    assert_eq!(filled[1].execution_ms, Some(360_000));
    assert_eq!(filled[2].signal_ms, 539_999);
    assert_eq!(filled[2].execution_ms, Some(540_000));
    assert_eq!(result.remaining_lots, 4);
    assert_eq!(report, paper_sim::simulate(&scenario).unwrap());
    // A close exactly at the preceding high is not a breakout.
    let mut equal = scenario.clone();
    equal.bars[2].open = "100".into();
    equal.bars[2].high = "110".into();
    equal.bars[2].low = "100".into();
    equal.bars[2].close = "100".into();
    let other = paper_sim::simulate(&equal).unwrap();
    assert!(other.results[0].attempts.iter().all(|a| a.signal_ms != 239_999));
}

#[test]
fn rejects_invalid_periods_or_insufficient_warmup() {
    for (entry_period, exit_period) in [(0, 0), (2, 0), (2, 3), (3, 2), (240, 1)] {
        let mut source = input();
        source.strategies[0].strategy = StrategyKind::DonchianBreakout { entry_period, exit_period };
        assert!(paper_sim::simulate(&source).is_err());
    }
}
