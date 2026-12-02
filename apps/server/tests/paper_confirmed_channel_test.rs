use trading_server::core::paper_sim::{self, ReplayInput, StrategyKind, StrategySpec};

fn fixture() -> ReplayInput {
    let mut input: ReplayInput =
        serde_json::from_str(include_str!("../config/paper_replay_example.json")).unwrap();
    input.strategies = vec![
        StrategySpec {
            id: "control".into(),
            strategy: StrategyKind::DonchianBreakout { entry_period: 2, exit_period: 2 },
        },
        StrategySpec {
            id: "confirmed".into(),
            strategy: StrategyKind::ConfirmedChannel {
                entry_period: 2, exit_period: 2,
                min_volume_ratio_bps: 12_000, max_signal_range_bps: 200,
            },
        },
    ];
    input
}

#[test]
fn confirmation_blocks_low_volume_breakout_and_preserves_delayed_execution() {
    let input = fixture();
    let report = paper_sim::simulate(&input).unwrap();
    let control = &report.results[0];
    let filtered = &report.results[1];
    assert!(control.attempts.iter().any(|a| a.signal_ms == 239_999));
    assert!(filtered.attempts.iter().all(|a| a.signal_ms != 239_999));
    let first = filtered.attempts.first().unwrap();
    assert_eq!(first.signal_ms, 299_999);
    assert_eq!(first.execution_ms, Some(300_000));
    assert!(first.filled_lots > 0);
    assert_eq!(report, paper_sim::simulate(&input).unwrap());
}

#[test]
fn subsequent_prices_cannot_change_earlier_attempts() {
    let input = fixture();
    let baseline = paper_sim::simulate(&input).unwrap();
    let mut changed = input.clone();
    let last = changed.bars.last_mut().unwrap();
    last.open = "150".into();
    last.high = "150".into();
    last.low = "150".into();
    last.close = "150".into();
    last.volume = "1000".into();
    let other = paper_sim::simulate(&changed).unwrap();
    let cutoff = changed.bars.last().unwrap().open_ms;
    for (left, right) in baseline.results.iter().zip(&other.results) {
        let before: Vec<_> = left.attempts.iter().filter(|a|
            a.execution_ms.is_some_and(|ms| ms < cutoff)).collect();
        let after: Vec<_> = right.attempts.iter().filter(|a|
            a.execution_ms.is_some_and(|ms| ms < cutoff)).collect();
        assert_eq!(before, after);
    }
}

#[test]
fn invalid_confirmation_parameters_and_warmup_refuse() {
    for (entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps) in [
        (0, 0, 12_000, 200), (2, 3, 12_000, 200), (3, 2, 12_000, 200),
        (2, 2, 9_999, 200), (2, 2, 50_001, 200),
        (2, 2, 12_000, 0), (2, 2, 12_000, 10_001),
    ] {
        let mut input = fixture();
        input.strategies[1].strategy = StrategyKind::ConfirmedChannel {
            entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps,
        };
        assert!(paper_sim::simulate(&input).is_err());
    }
}
