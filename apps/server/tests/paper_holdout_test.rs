use sha2::{Digest, Sha256};
use std::{fs, path::PathBuf, process::Command};
use trading_server::core::paper_sim::{
    self, ArchiveResearchInput, ReplayInput, WalkForwardConfig,
};

fn full() -> ArchiveResearchInput {
    let mut scenario: ReplayInput = serde_json::from_str(include_str!("../config/paper_replay_example.json")).unwrap();
    scenario.bars.truncate(8);
    ArchiveResearchInput {
        version: 1, source: "binance-spot-daily-file-v1".into(),
        source_id: "a".repeat(64), archive_head_sha256: "b".repeat(64),
        range_end_sha256: "c".repeat(64), scenario,
    }
}

fn development() -> ArchiveResearchInput {
    let mut input = full();
    input.scenario.bars.truncate(6);
    input.archive_head_sha256 = "d".repeat(64);
    input.range_end_sha256 = "e".repeat(64);
    input
}

fn config() -> WalkForwardConfig {
    WalkForwardConfig {
        train_bars: 4, test_bars: 2, min_train_fills: 1, max_train_drawdown_bps: 10_000,
    }
}

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("paper-holdout-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) { let _ = fs::remove_dir_all(&self.0); }
}

#[test]
fn freeze_development_and_test_exact_reserved_window() {
    let plan = paper_sim::holdout_plan(&development(), config()).unwrap();
    assert_eq!(plan.selected_strategy.as_deref(), Some("rsi"));
    assert_eq!(plan.development_bar_count, 6);
    let input = full();
    assert_eq!(plan.holdout_start_ms, input.scenario.bars[6].open_ms);
    assert_eq!(plan.holdout_end_ms, input.scenario.bars[7].open_ms + 59_999);
    let report = paper_sim::evaluate_holdout(&input, &plan).unwrap();
    assert!(!report.live_orders_enabled);
    let result = report.holdout_result.as_ref().unwrap();
    assert_eq!(result.id, "rsi");
    assert_eq!(result.initial_cash_atoms, input.scenario.account.initial_cash);
    assert_eq!(result.equity_curve.len(), 2);
    assert!(result.attempts.iter().all(|a| a.signal_ms >= plan.holdout_start_ms));
    assert_eq!(report, paper_sim::evaluate_holdout(&input, &plan).unwrap());
    let mut changed = input.clone();
    for bar in &mut changed.scenario.bars[6..] {
        bar.open = "200".into(); bar.high = "210".into();
        bar.low = "190".into(); bar.close = "205".into();
    }
    let other = paper_sim::evaluate_holdout(&changed, &plan).unwrap();
    assert_ne!(report.evaluation_sha256, other.evaluation_sha256);
    assert_eq!(report.canonical_plan_sha256, other.canonical_plan_sha256);
    assert_eq!(report.selected_strategy, other.selected_strategy);
}

#[test]
fn refuse_changed_warmup_strategy_settings_or_source_and_extra_missing_bars() {
    let plan = paper_sim::holdout_plan(&development(), config()).unwrap();
    let mut changed = full();
    changed.scenario.bars[0].volume = "19".into();
    assert!(paper_sim::evaluate_holdout(&changed, &plan).is_err());
    let mut changed = full();
    changed.scenario.execution.fee_bps += 1;
    assert!(paper_sim::evaluate_holdout(&changed, &plan).is_err());
    let mut changed = full();
    changed.source_id = "0".repeat(64);
    assert!(paper_sim::evaluate_holdout(&changed, &plan).is_err());
    let mut changed = full();
    changed.scenario.bars.pop();
    assert!(paper_sim::evaluate_holdout(&changed, &plan).is_err());
    let mut changed = full();
    let mut extra = changed.scenario.bars.last().unwrap().clone();
    extra.open_ms += 60_000;
    changed.scenario.bars.push(extra);
    assert!(paper_sim::evaluate_holdout(&changed, &plan).is_err());
    let mut forged = plan.clone();
    forged.selected_strategy = Some("ma".into());
    assert!(paper_sim::evaluate_holdout(&full(), &forged).is_err());
}

#[test]
fn no_eligible_strategy_has_no_fabricated_return() {
    let plan = paper_sim::holdout_plan(&development(), WalkForwardConfig {
        min_train_fills: 4, ..config()
    }).unwrap();
    assert!(plan.selected_strategy.is_none());
    assert!(paper_sim::evaluate_holdout(&full(), &plan).unwrap().holdout_result.is_none());
}

#[test]
fn cli_requires_independent_exact_plan_file_digest() {
    let dir = TempDir::new();
    let dev = dir.0.join("development.json");
    let input = dir.0.join("full.json");
    let plan = dir.0.join("plan.json");
    fs::write(&dev, serde_json::to_vec(&development()).unwrap()).unwrap();
    fs::write(&input, serde_json::to_vec(&full()).unwrap()).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_trading-server")).env_clear()
        .arg("paper-holdout-plan").arg("--input").arg(&dev)
        .args(["--train-bars","4","--holdout-bars","2","--min-train-fills","1","--max-train-drawdown-bps","10000"])
        .output().unwrap();
    assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stderr));
    let digest = hex::encode(Sha256::digest(&output.stdout));
    fs::write(&plan, &output.stdout).unwrap();
    let evaluate = |expected: &str| {
        Command::new(env!("CARGO_BIN_EXE_trading-server")).env_clear()
            .arg("paper-holdout-evaluate").arg("--input").arg(&input)
            .arg("--plan").arg(&plan).arg("--expected-plan-sha256").arg(expected)
            .output().unwrap()
    };
    let good = evaluate(&digest);
    assert!(good.status.success(), "{}", String::from_utf8_lossy(&good.stderr));
    let report: serde_json::Value = serde_json::from_slice(&good.stdout).unwrap();
    assert_eq!(report["mode"], "offline_paper_final_holdout");
    assert_eq!(report["live_orders_enabled"], false);
    let bad = evaluate(&"0".repeat(64));
    assert!(!bad.status.success() && bad.stdout.is_empty());
    let mut changed = output.stdout;
    changed.push(b' ');
    fs::write(&plan, changed).unwrap();
    let bad = evaluate(&digest);
    assert!(!bad.status.success() && bad.stdout.is_empty());
}
