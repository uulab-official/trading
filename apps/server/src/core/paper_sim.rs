//! Bounded, deterministic historical paper experiment. Never starts a worker,
//! sends an order, loads credentials, or connects to a network.

use anyhow::{anyhow, ensure, Context, Result};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{collections::{BTreeMap, BTreeSet}, fmt::Write as _, fs, io::{BufRead, Read, Write}, path::Path};

use super::{
    market_units::{MarketCatalog, MarketRules, UnitError},
    models::{Candle, normalize_market_symbol},
    paper_ledger::{Action, JournalEvent, LedgerError, OrderTerms, PaperConfig, PaperLedger, Side},
    paper_risk::{Mark, RiskObservation, RiskPolicy},
    paper_store::{IncrementalPaperWriter, JournalCheckpoint, PaperStore, MAX_EVENTS, SEGMENT_EVENTS,
        partitioned::{PartitionedPaperStore, MAX_PARTITION_EVENTS}},
};
use crate::strategy::{confirmed_channel::ConfirmedChannelStrategy, donchian::DonchianStrategy, ma_cross::MaCrossStrategy, rsi::RsiStrategy, Signal, Strategy, StrategyBinding};

const MAX_BARS: usize = 240;
/// Forward sessions have a larger but still bounded fixed-start history.
pub const MAX_FORWARD_BARS: usize = 24_576;
/// Separate opt-in partitioned forward limit, below the public archive bound.
pub const MAX_PARTITION_FORWARD_BARS: usize = 65_536;
/// Separate offline research bound; not a forward account capacity.
pub const MAX_RESEARCH_BARS: usize = 8192;
pub const MAX_RESEARCH_FOLDS: usize = 256;
const MAX_RESEARCH_INPUT_BYTES: u64 = 8 * 1024 * 1024;
const MAX_STRATEGIES: usize = 8;
const MAX_INPUT_BYTES: u64 = 2 * 1024 * 1024;
const MAX_FORWARD_INPUT_BYTES: u64 = 64 * 1024 * 1024;
const MAX_EXACT_F64: u64 = (1u64 << 53) - 1;
const BPS: u128 = 10_000;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReplayInput {
    pub version: u32,
    pub account: PaperConfig,
    pub risk: RiskPolicy,
    pub quote_scale: u32,
    pub market: MarketRules,
    pub timeframe: String,
    /// Bars before this index warm indicators only; no orders or valuation.
    pub warmup_bars: usize,
    pub execution: Execution,
    pub strategies: Vec<StrategySpec>,
    pub bars: Vec<ReplayBar>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Execution {
    pub buy_lots: u64,
    /// One or more complete bar indices after the signal; never same-bar fill.
    pub delay_bars: usize,
    pub fee_bps: u16,
    pub slippage_bps: u16,
    /// Percentage of PREVIOUS closed bar volume, not future current-bar volume.
    pub participation_bps: u16,
    pub style: OrderStyle,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum OrderStyle {
    Market,
    /// IOC at the delayed opening mark, limit fixed at the signal close.
    Limit { offset_bps: u16 },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StrategySpec {
    pub id: String,
    pub strategy: StrategyKind,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum StrategyKind {
    MaCross { fast: usize, slow: usize },
    Rsi { period: usize, oversold: u8, overbought: u8 },
    DonchianBreakout { entry_period: usize, exit_period: usize },
    ConfirmedChannel {
        entry_period: usize, exit_period: usize,
        min_volume_ratio_bps: u16, max_signal_range_bps: u16,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReplayBar {
    pub open_ms: u64,
    pub open: String,
    pub high: String,
    pub low: String,
    pub close: String,
    pub volume: String,
}

#[derive(Debug, Clone)]
struct Bar {
    open_ms: u64,
    close_ms: u64,
    open: u64,
    high: u64,
    low: u64,
    close: u64,
    volume: u64,
}

#[derive(Debug, Clone)]
struct Intent {
    side: Side,
    lots: u64,
    signal_ms: u64,
    signal_price: u64,
    due: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AttemptStatus {
    Filled,
    PartialThenCanceled,
    LimitNotMet,
    NoLiquidity,
    InvalidTerms,
    RiskOrBalanceRejected,
    Expired,
    AwaitingNextBar,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Attempt {
    pub side: Side,
    pub signal_ms: u64,
    pub execution_ms: Option<u64>,
    pub requested_lots: u64,
    pub filled_lots: u64,
    pub fill_price_atoms_per_lot: Option<u64>,
    pub fee_atoms: u64,
    pub status: AttemptStatus,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct EquityPoint {
    pub at_ms: u64,
    pub equity_atoms: u64,
    pub drawdown_bps: u16,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct StrategyReport {
    pub id: String,
    pub initial_cash_atoms: u64,
    pub final_cash_atoms: u64,
    pub final_equity_atoms: u64,
    pub realized_pnl_atoms: i128,
    pub unrealized_pnl_atoms: i128,
    /// Integer basis points, truncated toward zero; not annualized.
    pub return_bps: i128,
    pub max_sampled_drawdown_bps: u16,
    pub fees_atoms: u64,
    pub fills: usize,
    pub buy_signals: usize,
    pub sell_signals: usize,
    pub buys_halted: bool,
    pub remaining_lots: u64,
    pub journal_events: usize,
    pub attempts: Vec<Attempt>,
    pub equity_curve: Vec<EquityPoint>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ReplayReport {
    pub mode: &'static str,
    pub scenario_sha256: String,
    pub base_asset: String,
    pub quote_asset: String,
    pub quote_scale: u32,
    pub evaluation_start_ms: u64,
    pub evaluation_end_ms: u64,
    pub warmup_bars: usize,
    pub results: Vec<StrategyReport>,
}

struct Prepared {
    catalog: MarketCatalog,
    bars: Vec<Bar>,
    symbol: String,
    tick: u64,
    fingerprint: String,
}

struct Run {
    report: StrategyReport,
    ledger: PaperLedger,
}

pub fn read_input(path: &Path) -> Result<ReplayInput> {
    ensure!(fs::metadata(path)?.is_file(), "Replay input must be a regular file");
    let mut bytes = Vec::new();
    fs::File::open(path)?.take(MAX_INPUT_BYTES + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= MAX_INPUT_BYTES, "Replay input too large");
    Ok(serde_json::from_slice(&bytes).context("Invalid replay scenario")?)
}

fn interval(timeframe: &str) -> Result<u64> {
    Ok(match timeframe {
        "1m" => 60_000, "3m" => 180_000, "5m" => 300_000,
        "15m" => 900_000, "30m" => 1_800_000, "1h" => 3_600_000,
        "2h" => 7_200_000, "4h" => 14_400_000, "6h" => 21_600_000,
        "8h" => 28_800_000, "12h" => 43_200_000, "1d" => 86_400_000,
        _ => anyhow::bail!("Replay requires a supported fixed UTC interval"),
    })
}

fn valid_name(name: &str) -> bool {
    !name.is_empty() && name.len() <= 32
        && name.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
}

fn prepare_bounded(input: &ReplayInput, max_bars: usize) -> Result<Prepared> {
    ensure!(input.version == 1, "Unsupported replay version");
    PaperLedger::new(input.account.clone())?;
    input.risk.validate().map_err(|e| anyhow!("Invalid risk policy: {e:?}"))?;
    ensure!(input.bars.len() >= 2 && input.bars.len() <= max_bars, "Replay bar count outside bounds");
    ensure!(input.warmup_bars < input.bars.len(), "Warmup consumes evaluation window");
    ensure!(!input.strategies.is_empty() && input.strategies.len() <= MAX_STRATEGIES, "Invalid strategy count");
    ensure!(input.execution.buy_lots > 0 && input.execution.delay_bars > 0
        && input.execution.delay_bars <= MAX_BARS && input.execution.fee_bps <= 10_000
        && input.execution.slippage_bps < 10_000
        && (1..=10_000).contains(&input.execution.participation_bps), "Invalid simulation execution parameters");
    if let OrderStyle::Limit { offset_bps } = input.execution.style {
        ensure!(offset_bps < 10_000, "Invalid limit offset");
    }
    let mut names = BTreeSet::new();
    for spec in &input.strategies {
        ensure!(valid_name(&spec.id) && names.insert(spec.id.to_ascii_lowercase()), "Invalid or duplicate strategy ID");
        match spec.strategy {
            StrategyKind::MaCross { fast, slow } => {
                ensure!(fast > 0 && slow > fast && slow <= MAX_BARS, "Invalid moving-average periods");
                ensure!(input.warmup_bars >= slow - 1, "Insufficient MA warmup");
            }
            StrategyKind::Rsi { period, oversold, overbought } => {
                ensure!(period > 0 && period < MAX_BARS && oversold < overbought && overbought <= 100, "Invalid RSI parameters");
                ensure!(input.warmup_bars >= period, "Insufficient RSI warmup");
            }
            StrategyKind::DonchianBreakout { entry_period, exit_period } => {
                ensure!(exit_period > 0 && exit_period <= entry_period && entry_period < MAX_BARS, "Invalid breakout periods");
                ensure!(input.warmup_bars >= entry_period, "Insufficient breakout warmup");
            }
            StrategyKind::ConfirmedChannel {
                entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps,
            } => {
                ensure!(entry_period >= 2 && exit_period > 0 && exit_period <= entry_period
                    && entry_period < MAX_BARS, "Invalid confirmed channel periods");
                ensure!((10_000..=50_000).contains(&min_volume_ratio_bps)
                    && (1..=10_000).contains(&max_signal_range_bps), "Invalid confirmation bounds");
                ensure!(input.warmup_bars >= entry_period, "Insufficient confirmed channel warmup");
            }
        }
    }
    let step = interval(&input.timeframe)?;
    let symbol = normalize_market_symbol(&format!("{}{}", input.market.base_asset, input.account.quote_asset))?;
    let mut catalog = MarketCatalog::new(&input.account.quote_asset, input.quote_scale)?;
    catalog.register(input.market.clone())?;
    let asset = input.market.base_asset.as_str();
    let tick = catalog.tick_atoms(&input.account, asset)?;
    let mut bars = Vec::with_capacity(input.bars.len());
    let mut previous: Option<u64> = None;
    for raw in &input.bars {
        ensure!(raw.open_ms > 0 && raw.open_ms % step == 0, "Unaligned or zero candle timestamp");
        if let Some(last) = previous {
            ensure!(last.checked_add(step) == Some(raw.open_ms), "Missing, duplicated or out-of-order candle");
        }
        let close_ms = raw.open_ms.checked_add(step - 1).context("Candle time overflow")?;
        for t in [raw.open_ms, close_ms] {
            ensure!(DateTime::<Utc>::from_timestamp_millis(i64::try_from(t)?).is_some(), "Unsupported candle timestamp");
        }
        let convert = |value: &str| catalog.mark_price_atoms(&input.account, asset, value);
        let (open, high, low, close) = (convert(&raw.open)?, convert(&raw.high)?, convert(&raw.low)?, convert(&raw.close)?);
        let volume = catalog.volume_lots(&input.account, asset, &raw.volume)?;
        ensure!(low <= open.min(close) && high >= open.max(close), "Invalid OHLC range");
        ensure!([open, high, low, close, volume].iter().all(|v| *v <= MAX_EXACT_F64), "Indicator input exceeds exact integer f64 range");
        bars.push(Bar { open_ms: raw.open_ms, close_ms, open, high, low, close, volume });
        previous = Some(raw.open_ms);
    }
    // The complete immutable scenario, including unit rules, execution policy,
    // strategy parameters and historical input, is bound to each output account.
    let fingerprint = hex::encode(Sha256::digest(serde_json::to_vec(input)?));
    Ok(Prepared { catalog, bars, symbol, tick, fingerprint })
}

fn event(id: String, action: Action) -> JournalEvent {
    JournalEvent { event_id: id, action }
}

fn frame(asset: &str, at: u64, price: u64) -> RiskObservation {
    RiskObservation {
        at_ms: at,
        marks: BTreeMap::from([(asset.to_owned(), Mark { price, source_ms: at })]),
    }
}

fn observe(ledger: &mut PaperLedger, id: String, observation: RiskObservation, max_dd: &mut u16) -> Result<EquityPoint> {
    let time = observation.at_ms;
    ledger.apply(event(id, Action::ObserveRisk(observation)))?;
    let report = ledger.active_snapshot()?.risk.context("Missing replay risk policy")?
        .last_report.context("Missing replay observation")?;
    *max_dd = (*max_dd).max(report.drawdown_bps);
    Ok(EquityPoint { at_ms: time, equity_atoms: report.equity, drawdown_bps: report.drawdown_bps })
}

/// Price rounding is adverse for execution (buy up, sell down) and never
/// violates the specified limit when constructing a limit (buy down, sell up).
fn adjusted(price: u64, tick: u64, side: Side, bps: u16, execution: bool) -> Result<u64> {
    let factor = match side {
        Side::Buy => BPS + u128::from(bps),
        Side::Sell => BPS - u128::from(bps),
    };
    let numerator = u128::from(price) * factor;
    let denominator = u128::from(tick) * BPS;
    let round_up = matches!((side, execution), (Side::Buy, true) | (Side::Sell, false));
    let ticks = numerator / denominator + u128::from(round_up && numerator % denominator != 0);
    Ok(u64::try_from(ticks.checked_mul(u128::from(tick)).context("Price overflow")?)?)
}

fn fee(lots: u64, price: u64, bps: u16) -> Result<u64> {
    let gross = lots.checked_mul(price).context("Notional overflow")?;
    let numerator = u128::from(gross) * u128::from(bps);
    Ok(u64::try_from(numerator / BPS + u128::from(numerator % BPS != 0))?)
}

fn expected_rejection(error: LedgerError) -> bool {
    matches!(error, LedgerError::RiskLimit | LedgerError::BuysHalted
        | LedgerError::InsufficientCash | LedgerError::InsufficientLots)
}

fn invalid_terms(error: UnitError) -> bool {
    matches!(error, UnitError::OffGrid | UnitError::QuantityBounds | UnitError::PriceBounds | UnitError::NotionalBounds)
}

fn execute(
    input: &ReplayInput, prepared: &Prepared, ledger: &mut PaperLedger,
    index: usize, intent: Intent, observation: &RiskObservation,
) -> Result<Attempt> {
    let bar = &prepared.bars[index];
    let e = &input.execution;
    let mut attempt = Attempt {
        side: intent.side, signal_ms: intent.signal_ms, execution_ms: Some(bar.open_ms),
        requested_lots: intent.lots, filled_lots: 0, fill_price_atoms_per_lot: None,
        fee_atoms: 0, status: AttemptStatus::InvalidTerms,
    };
    let asset = &input.market.base_asset;
    let fill_price = adjusted(bar.open, prepared.tick, intent.side, e.slippage_bps, true)?;
    let limit_price = match e.style {
        OrderStyle::Market => fill_price,
        OrderStyle::Limit { offset_bps } => adjusted(intent.signal_price, prepared.tick, intent.side, offset_bps, false)?,
    };
    if let Err(error) = prepared.catalog.validate_integer_price(&input.account, asset, fill_price) {
        if invalid_terms(error) { return Ok(attempt); }
        return Err(error.into());
    }
    let order_id = format!("bar-{index}-order");
    let terms = OrderTerms {
        order_id: order_id.clone(), asset: asset.clone(), side: intent.side,
        lots: intent.lots, limit_price, max_fee: fee(intent.lots, limit_price.max(fill_price), e.fee_bps)?,
    };
    if let Err(error) = prepared.catalog.validate_integer_terms(&input.account, &terms) {
        if invalid_terms(error) { return Ok(attempt); }
        return Err(error.into());
    }
    let submit = if intent.side == Side::Buy {
        Action::GuardedSubmit { terms, observation: observation.clone() }
    } else {
        Action::Submit(terms)
    };
    if let Err(error) = ledger.apply(event(format!("bar-{index}-submit"), submit)) {
        if expected_rejection(error) {
            attempt.status = AttemptStatus::RiskOrBalanceRejected;
            return Ok(attempt);
        }
        return Err(error.into());
    }

    let crosses = match intent.side {
        Side::Buy => fill_price <= limit_price,
        Side::Sell => fill_price >= limit_price,
    };
    // The signal is available only at the previous close. At the delayed open,
    // we can use the previously completed volume as a conservative proxy.
    let available = u64::try_from(u128::from(prepared.bars[index - 1].volume)
        * u128::from(e.participation_bps) / BPS)?;
    let lots = intent.lots.min(available);
    if !crosses {
        attempt.status = AttemptStatus::LimitNotMet;
    } else if lots == 0 {
        attempt.status = AttemptStatus::NoLiquidity;
    } else {
        let paid = fee(lots, fill_price, e.fee_bps)?;
        let fill = if intent.side == Side::Buy {
            Action::GuardedFill {
                order_id: order_id.clone(), lots, price: fill_price, fee: paid,
                observation: observation.clone(),
            }
        } else {
            Action::Fill { order_id: order_id.clone(), lots, price: fill_price, fee: paid }
        };
        match ledger.apply(event(format!("bar-{index}-fill"), fill)) {
            Ok(_) => {
                attempt.filled_lots = lots;
                attempt.fee_atoms = paid;
                attempt.fill_price_atoms_per_lot = Some(fill_price);
                attempt.status = if lots == intent.lots { AttemptStatus::Filled } else { AttemptStatus::PartialThenCanceled };
            }
            Err(error) if expected_rejection(error) => attempt.status = AttemptStatus::RiskOrBalanceRejected,
            Err(error) => return Err(error.into()),
        }
    }
    // IOC simulation: a partial or unfilled order never remains outstanding.
    if attempt.filled_lots < intent.lots {
        ledger.apply(event(format!("bar-{index}-cancel"), Action::Cancel { order_id }))?;
    }
    Ok(attempt)
}

fn strategy(spec: &StrategySpec, input: &ReplayInput, prepared: &Prepared) -> Result<StrategyBinding> {
    let implementation: Box<dyn Strategy> = match spec.strategy {
        StrategyKind::MaCross { fast, slow } => Box::new(MaCrossStrategy::new(spec.id.clone(), fast, slow)),
        StrategyKind::Rsi { period, oversold, overbought } => Box::new(RsiStrategy::new(
            spec.id.clone(), period, f64::from(oversold), f64::from(overbought))),
        StrategyKind::DonchianBreakout { entry_period, exit_period } => Box::new(DonchianStrategy::new(
            spec.id.clone(), entry_period, exit_period)),
        StrategyKind::ConfirmedChannel {
            entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps,
        } => Box::new(ConfirmedChannelStrategy::new(
            spec.id.clone(), entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps)),
    };
    StrategyBinding::new(&prepared.symbol, &input.timeframe, implementation)
}

struct ReplayRunner {
    ledger: PaperLedger,
    strategy: StrategyBinding,
    pending: Option<Intent>,
    attempts: Vec<Attempt>,
    equity_curve: Vec<EquityPoint>,
    buy_signals: usize,
    sell_signals: usize,
    max_dd: u16,
    processed_bars: usize,
}

impl ReplayRunner {
    fn new(input: &ReplayInput, prepared: &Prepared, spec: &StrategySpec) -> Result<Self> {
        Self::with_binding(input, strategy(spec, input, prepared)?)
    }

    fn with_binding(input: &ReplayInput, strategy: StrategyBinding) -> Result<Self> {
        let mut ledger = PaperLedger::new(input.account.clone())?;
        ledger.apply(event("risk-policy".into(), Action::ConfigureRisk(input.risk)))?;
        Ok(Self {
            ledger, strategy, pending: None,
            attempts: Vec::new(), equity_curve: Vec::new(), buy_signals: 0,
            sell_signals: 0, max_dd: 0, processed_bars: 0,
        })
    }

    /// Only process the new validated suffix. The caller must pin all previous
    /// bars and parameters before reusing a runner across multiple requests.
    fn consume(&mut self, input: &ReplayInput, prepared: &Prepared, seal_bars: bool, event_limit: i64) -> Result<()> {
        let Self { ledger, strategy, pending, attempts, equity_curve,
            buy_signals, sell_signals, max_dd, processed_bars } = self;
        let asset = input.market.base_asset.as_str();
        for (index, bar) in prepared.bars.iter().enumerate().skip(*processed_bars) {
            if index >= input.warmup_bars {
                let opening = frame(asset, bar.open_ms, bar.open);
                observe(ledger, format!("bar-{index}-open"), opening.clone(), max_dd)?;
                if pending.as_ref().is_some_and(|intent| intent.due == index) {
                    let intent = pending.take().context("Missing due simulation intent")?;
                    attempts.push(execute(input, prepared, ledger, index, intent, &opening)?);
                    observe(ledger, format!("bar-{index}-after"), opening, max_dd)?;
                }
                equity_curve.push(observe(ledger, format!("bar-{index}-close"),
                    frame(asset, bar.close_ms, bar.close), max_dd)?);
            }
            let candle = Candle {
                symbol: prepared.symbol.clone(), timeframe: input.timeframe.clone(),
                timestamp: DateTime::<Utc>::from_timestamp_millis(i64::try_from(bar.open_ms)?).context("Invalid candle time")?,
                open: bar.open as f64, high: bar.high as f64, low: bar.low as f64,
                close: bar.close as f64, volume: bar.volume as f64,
            };
            let signal = strategy.on_candle(&candle)?.context("Replay strategy skipped validated candle")?;
            // Seal the original exact decimal input, even if this bar had no fill
            // or was used only for indicator warmup. No financial state changes.
            if seal_bars {
                let sha256 = hex::encode(Sha256::digest(serde_json::to_vec(&input.bars[index])?));
                ledger.apply(event(format!("bar-{index}-seal"), Action::SealReplayBar {
                    open_ms: bar.open_ms, sha256,
                }))?;
            }
            if index < input.warmup_bars { continue; }
            match signal {
                Signal::Buy => *buy_signals += 1,
                Signal::Sell => *sell_signals += 1,
                Signal::Hold => {}
            }
            let account = ledger.active_snapshot()?;
            let held = account.holdings.get(asset).map_or(0, |holding| holding.lots);
            if pending.is_none() {
                let side_lots = match signal {
                    Signal::Buy if held == 0 && !account.buys_halted => Some((Side::Buy, input.execution.buy_lots)),
                    Signal::Sell if held > 0 => Some((Side::Sell, held)),
                    _ => None,
                };
                if let Some((side, lots)) = side_lots {
                    *pending = Some(Intent {
                        side, lots, signal_ms: bar.close_ms, signal_price: bar.close,
                        due: index.checked_add(input.execution.delay_bars).context("Intent delay overflow")?,
                    });
                }
            }
        }
        *processed_bars = prepared.bars.len();
        ensure!(ledger.journal().len() <= event_limit as usize, "Replay journal capacity exceeded");
        Ok(())
    }

    fn report(&self, input: &ReplayInput, id: &str, seal_bars: bool, event_limit: i64) -> Result<StrategyReport> {
        let mut attempts = self.attempts.clone();
        if let Some(intent) = self.pending.as_ref() {
            attempts.push(Attempt { side: intent.side, signal_ms: intent.signal_ms,
                execution_ms: None, requested_lots: intent.lots, filled_lots: 0,
                fill_price_atoms_per_lot: None, fee_atoms: 0, status: if seal_bars { AttemptStatus::AwaitingNextBar } else { AttemptStatus::Expired } });
        }
        ensure!(self.ledger.journal().len() <= event_limit as usize, "Replay journal capacity exceeded");
        let account = self.ledger.active_snapshot()?;
        let last = account.risk.as_ref().and_then(|risk| risk.last_report.as_ref()).context("No evaluation sample")?;
        let fees_atoms = attempts.iter().try_fold(0u64, |total, a| total.checked_add(a.fee_atoms).context("Report fee overflow"))?;
        Ok(StrategyReport {
            id: id.to_owned(), initial_cash_atoms: input.account.initial_cash,
            final_cash_atoms: account.cash, final_equity_atoms: last.equity,
            realized_pnl_atoms: account.realized_pnl, unrealized_pnl_atoms: last.unrealized_pnl,
            return_bps: (i128::from(last.equity) - i128::from(input.account.initial_cash)) * 10_000 / i128::from(input.account.initial_cash),
            max_sampled_drawdown_bps: self.max_dd, fees_atoms,
            fills: attempts.iter().filter(|a| a.filled_lots > 0).count(),
            buy_signals: self.buy_signals, sell_signals: self.sell_signals, buys_halted: account.buys_halted,
            remaining_lots: account.holdings.get(&input.market.base_asset).map_or(0, |h| h.lots),
            journal_events: self.ledger.journal().len(), attempts, equity_curve: self.equity_curve.clone(),
        })
    }
}

fn run_one(input: &ReplayInput, prepared: &Prepared, spec: &StrategySpec, seal_bars: bool, event_limit: i64) -> Result<Run> {
    let mut runner = ReplayRunner::new(input, prepared, spec)?;
    runner.consume(input, prepared, seal_bars, event_limit)?;
    let report = runner.report(input, &spec.id, seal_bars, event_limit)?;
    Ok(Run { report, ledger: runner.ledger })
}

fn experiment(input: &ReplayInput) -> Result<(ReplayReport, Vec<Run>)> {
    experiment_mode(input, false)
}

fn experiment_mode(input: &ReplayInput, seal_bars: bool) -> Result<(ReplayReport, Vec<Run>)> {
    experiment_bounded(input, seal_bars, if seal_bars { MAX_FORWARD_BARS } else { MAX_BARS }, MAX_EVENTS)
}

fn experiment_bounded(input: &ReplayInput, seal_bars: bool, max_bars: usize, event_limit: i64)
    -> Result<(ReplayReport, Vec<Run>)> {
    let prepared = prepare_bounded(input, max_bars)?;
    let runs = input.strategies.iter().map(|spec| run_one(input, &prepared, spec, seal_bars, event_limit)).collect::<Result<Vec<_>>>()?;
    let report = ReplayReport {
        mode: if seal_bars { "offline_paper_forward_reconstruction" } else { "offline_paper_replay" }, scenario_sha256: prepared.fingerprint,
        base_asset: input.market.base_asset.clone(), quote_asset: input.account.quote_asset.clone(),
        quote_scale: input.quote_scale, evaluation_start_ms: prepared.bars[input.warmup_bars].open_ms,
        evaluation_end_ms: prepared.bars.last().context("Empty replay")?.close_ms,
        warmup_bars: input.warmup_bars, results: runs.iter().map(|run| run.report.clone()).collect(),
    };
    Ok((report, runs))
}

pub fn simulate(input: &ReplayInput) -> Result<ReplayReport> {
    Ok(experiment(input)?.0)
}


#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WalkForwardConfig {
    pub train_bars: usize,
    pub test_bars: usize,
    pub min_train_fills: usize,
    pub max_train_drawdown_bps: u16,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TrainingCandidate {
    pub id: String,
    pub final_equity_atoms: u64,
    pub return_bps: i128,
    pub max_sampled_drawdown_bps: u16,
    pub fills: usize,
    pub buys_halted: bool,
    pub eligible: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct WalkForwardFold {
    pub fold: usize,
    pub train_start_ms: u64,
    pub train_end_ms: u64,
    pub test_start_ms: u64,
    pub test_end_ms: u64,
    pub training_candidates: Vec<TrainingCandidate>,
    pub selected_strategy: Option<String>,
    pub test_result: Option<StrategyReport>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct WalkForwardReport {
    pub mode: &'static str,
    pub scenario_sha256: String,
    pub experiment_sha256: String,
    pub base_asset: String,
    pub quote_asset: String,
    pub quote_scale: u32,
    pub config: WalkForwardConfig,
    pub warmup_bars: usize,
    pub unused_trailing_bars: usize,
    pub evaluated_folds: usize,
    pub skipped_folds: usize,
    /// Independent fold mean, not compounded or annualized.
    pub mean_test_return_bps: Option<i128>,
    pub worst_test_drawdown_bps: Option<u16>,
    pub positive_test_folds: usize,
    pub folds: Vec<WalkForwardFold>,
}

fn select_training(
    training: &ReplayInput, config: WalkForwardConfig,
) -> Result<(Vec<TrainingCandidate>, Option<String>)> {
    let train_report = simulate(training)?;
    let candidates: Vec<TrainingCandidate> = train_report.results.iter().map(|r| TrainingCandidate {
        id: r.id.clone(), final_equity_atoms: r.final_equity_atoms, return_bps: r.return_bps,
        max_sampled_drawdown_bps: r.max_sampled_drawdown_bps,
        fills: r.fills, buys_halted: r.buys_halted,
        eligible: !r.buys_halted && r.fills >= config.min_train_fills
            && r.max_sampled_drawdown_bps <= config.max_train_drawdown_bps,
    }).collect();
    // Exact marked equity ranks equal-starting-cash candidates.
    // Ties prefer lower drawdown, then lexicographically smaller ID.
    let chosen = candidates.iter().filter(|c| c.eligible).max_by(|a,b| {
        a.final_equity_atoms.cmp(&b.final_equity_atoms)
            .then_with(|| b.max_sampled_drawdown_bps.cmp(&a.max_sampled_drawdown_bps))
            .then_with(|| b.id.cmp(&a.id))
    }).map(|c| c.id.clone());
    Ok((candidates, chosen))
}

/// Rolling train-only candidate selection. The selected test uses only
/// prior warmup bars and fresh cash, never the training account's positions.
/// Skipped folds have no fabricated return. No database writes occur.
pub fn walk_forward(input: &ReplayInput, config: WalkForwardConfig) -> Result<WalkForwardReport> {
    walk_forward_bounded(input, config, MAX_BARS, 32)
}

fn walk_forward_bounded(
    input: &ReplayInput, config: WalkForwardConfig, max_bars: usize, max_folds: usize,
) -> Result<WalkForwardReport> {
    let prepared = prepare_bounded(input, max_bars)?;
    ensure!(
        config.train_bars >= 2 && config.test_bars >= 2
            && config.min_train_fills > 0 && config.min_train_fills <= config.train_bars
            && config.max_train_drawdown_bps <= 10_000,
        "Invalid walk-forward parameters"
    );
    let first_test = input.warmup_bars.checked_add(config.train_bars)
        .context("Walk-forward window overflow")?;
    let test_window = input.warmup_bars.checked_add(config.test_bars)
        .context("Walk-forward window overflow")?;
    ensure!(first_test <= MAX_BARS && test_window <= MAX_BARS,
        "Individual training/test replay exceeds bar capacity");
    let remaining = input.bars.len().checked_sub(first_test)
        .context("Insufficient bars for walk-forward training")?;
    let count = remaining / config.test_bars;
    ensure!((1..=max_folds).contains(&count), "Walk-forward fold count outside bounds");
    let mut folds = Vec::with_capacity(count);
    let (mut evaluated, mut positive, mut total_return) = (0usize, 0usize, 0i128);
    let mut worst_drawdown: Option<u16> = None;
    // Clone the immutable template once, rather than the entire archive
    // for every rolling fold. Only the bounded individual window is replayed.
    let mut fixed = input.clone();
    fixed.bars.clear();
    for i in 0..count {
        let train_start = input.warmup_bars + i * config.test_bars;
        let test_start = train_start + config.train_bars;
        let test_end = test_start + config.test_bars;
        let mut training = fixed.clone();
        training.bars = input.bars[train_start - input.warmup_bars..test_start].to_vec();
        let (candidates, chosen) = select_training(&training, config)?;
        let test_result = if let Some(id) = &chosen {
            let mut testing = fixed.clone();
            testing.bars = input.bars[test_start - input.warmup_bars..test_end].to_vec();
            testing.strategies = vec![input.strategies.iter().find(|s| &s.id == id)
                .context("Selected strategy not found")?.clone()];
            let result = simulate(&testing)?.results.into_iter().next()
                .context("Missing selected test result")?;
            evaluated += 1;
            if result.final_equity_atoms > result.initial_cash_atoms { positive += 1; }
            total_return = total_return.checked_add(result.return_bps).context("Fold return overflow")?;
            worst_drawdown = Some(worst_drawdown.map_or(result.max_sampled_drawdown_bps,
                |previous| previous.max(result.max_sampled_drawdown_bps)));
            Some(result)
        } else { None };
        folds.push(WalkForwardFold {
            fold: i + 1,
            train_start_ms: prepared.bars[train_start].open_ms,
            train_end_ms: prepared.bars[test_start - 1].close_ms,
            test_start_ms: prepared.bars[test_start].open_ms,
            test_end_ms: prepared.bars[test_end - 1].close_ms,
            training_candidates: candidates, selected_strategy: chosen, test_result,
        });
    }
    let experiment_sha256 = hex::encode(Sha256::digest(
        serde_json::to_vec(&(&prepared.fingerprint, config))?));
    Ok(WalkForwardReport {
        mode: "offline_paper_walk_forward", scenario_sha256: prepared.fingerprint,
        experiment_sha256, base_asset: input.market.base_asset.clone(),
        quote_asset: input.account.quote_asset.clone(), quote_scale: input.quote_scale,
        config, warmup_bars: input.warmup_bars, unused_trailing_bars: remaining % config.test_bars,
        evaluated_folds: evaluated, skipped_folds: count - evaluated,
        mean_test_return_bps: if evaluated == 0 { None } else { Some(total_return / evaluated as i128) },
        worst_test_drawdown_bps: worst_drawdown, positive_test_folds: positive, folds,
    })
}


#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ArchiveResearchInput {
    pub version: u32,
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    pub range_end_sha256: String,
    pub scenario: ReplayInput,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RegimeFold {
    pub fold: usize,
    /// Price direction across the test window, known only after the test.
    pub realized_market_direction: &'static str,
    /// Underlying price change, NOT an executable buy-and-hold benchmark.
    pub underlying_price_change_bps: i128,
    pub selected_strategy: Option<String>,
    pub strategy_return_bps: Option<i128>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ArchiveResearchReport {
    pub mode: &'static str,
    pub live_orders_enabled: bool,
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    pub range_end_sha256: String,
    pub research_sha256: String,
    pub input_bar_count: usize,
    pub max_bar_count: usize,
    pub max_fold_count: usize,
    pub window_start_ms: u64,
    pub window_end_ms: u64,
    pub worst_test_return_bps: Option<i128>,
    pub median_test_return_bps: Option<i128>,
    pub negative_test_folds: usize,
    pub flat_test_folds: usize,
    pub selection_counts: BTreeMap<String, usize>,
    pub market_regimes: Vec<RegimeFold>,
    pub research: WalkForwardReport,
}

pub fn read_archive_research_input(path: &Path) -> Result<ArchiveResearchInput> {
    ensure!(fs::metadata(path)?.is_file(), "Archive research input must be a regular file");
    let mut bytes = Vec::new();
    fs::File::open(path)?.take(MAX_RESEARCH_INPUT_BYTES + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= MAX_RESEARCH_INPUT_BYTES, "Archive research input too large");
    Ok(serde_json::from_slice(&bytes).context("Invalid archive research scenario")?)
}


fn validate_research_source(input: &ArchiveResearchInput) -> Result<()> {
    ensure!(input.version == 1, "Unsupported archive research version");
    ensure!(matches!(input.source.as_str(), "binance-spot-public-utc-v1" | "binance-spot-daily-file-v1" | "synthetic-fixture-v1"),
        "Unsupported research source");
    ensure!(valid_digest(&input.source_id) && valid_digest(&input.archive_head_sha256)
        && valid_digest(&input.range_end_sha256), "Invalid archive research provenance");
    Ok(())
}

/// Bounded continuous historical account replay, independent of the
/// rolling research folds. No selection, persistent accounts or broker.
pub const MAX_CONTINUOUS_RESEARCH_BARS: usize = 2048;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ContinuousResearchReport {
    pub mode: &'static str,
    pub live_orders_enabled: bool,
    pub safe_to_submit: bool,
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    pub range_end_sha256: String,
    pub input_bar_count: usize,
    pub replay: ReplayReport,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub fixed_entry_reference: Option<StrategyReport>,
}

const REFERENCE_ID: &str = "fixed-entry-reference";

/// This reference is internal to the continuous research command. It is
/// not a StrategyKind, is not selectable by walk-forward research, and
/// is not registered with the worker. It emits exactly one buy signal
/// at the first evaluated close, regardless of price direction.
struct FixedEntryReference {
    remaining_warmup: usize,
    emitted: bool,
}

impl Strategy for FixedEntryReference {
    fn name(&self) -> &str { REFERENCE_ID }

    fn on_candle(&mut self, _candle: &Candle) -> Signal {
        if self.remaining_warmup > 0 {
            self.remaining_warmup -= 1;
            Signal::Hold
        } else if !self.emitted {
            self.emitted = true;
            Signal::Buy
        } else {
            Signal::Hold
        }
    }

    fn get_parameters(&self) -> serde_json::Value {
        serde_json::json!({"kind": "fixed_entry_reference_v1"})
    }
}

fn fixed_entry_reference(scenario: &ReplayInput) -> Result<StrategyReport> {
    let prepared = prepare_bounded(scenario, MAX_CONTINUOUS_RESEARCH_BARS)?;
    ensure!(scenario.strategies.iter().all(|spec|
        !spec.id.eq_ignore_ascii_case(REFERENCE_ID)), "Reserved benchmark ID");
    let binding = StrategyBinding::new(&prepared.symbol, &scenario.timeframe,
        Box::new(FixedEntryReference { remaining_warmup: scenario.warmup_bars, emitted: false }))?;
    let mut runner = ReplayRunner::with_binding(scenario, binding)?;
    runner.consume(scenario, &prepared, false, MAX_EVENTS)?;
    runner.report(scenario, REFERENCE_ID, false, MAX_EVENTS)
}

pub fn continuous_research(input: &ArchiveResearchInput) -> Result<ContinuousResearchReport> {
    continuous_research_inner(input, false)
}

pub fn continuous_research_with_reference(input: &ArchiveResearchInput) -> Result<ContinuousResearchReport> {
    continuous_research_inner(input, true)
}

fn continuous_research_inner(input: &ArchiveResearchInput, include_reference: bool) -> Result<ContinuousResearchReport> {
    validate_research_source(input)?;
    let (replay, _) = experiment_bounded(
        &input.scenario, false, MAX_CONTINUOUS_RESEARCH_BARS, MAX_EVENTS,
    )?;
    Ok(ContinuousResearchReport {
        mode: "offline_paper_continuous_research",
        live_orders_enabled: false,
        safe_to_submit: false,
        source: input.source.clone(),
        source_id: input.source_id.clone(),
        archive_head_sha256: input.archive_head_sha256.clone(),
        range_end_sha256: input.range_end_sha256.clone(),
        input_bar_count: input.scenario.bars.len(),
        replay,
        fixed_entry_reference: if include_reference {
            Some(fixed_entry_reference(&input.scenario)?)
        } else { None },
    })
}

/// Freeze one strategy using a development-only archive input. The future
/// holdout bars must not be supplied to this function.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HoldoutPlan {
    pub version: u32,
    pub mode: String,
    pub live_orders_enabled: bool,
    pub source: String,
    pub source_id: String,
    pub development_archive_head: String,
    pub development_range_end: String,
    pub development_scenario_sha256: String,
    pub development_bar_count: usize,
    pub selection_start_ms: u64,
    pub selection_end_ms: u64,
    pub holdout_start_ms: u64,
    pub holdout_end_ms: u64,
    /// test_bars is the exact reserved holdout length.
    pub config: WalkForwardConfig,
    pub training_candidates: Vec<TrainingCandidate>,
    pub selected_strategy: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct HoldoutReport {
    pub mode: &'static str,
    pub live_orders_enabled: bool,
    pub canonical_plan_sha256: String,
    pub evaluation_sha256: String,
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    pub range_end_sha256: String,
    pub full_scenario_sha256: String,
    pub development_scenario_sha256: String,
    pub holdout_start_ms: u64,
    pub holdout_end_ms: u64,
    pub selected_strategy: Option<String>,
    pub holdout_result: Option<StrategyReport>,
}

pub fn holdout_plan(input: &ArchiveResearchInput, config: WalkForwardConfig) -> Result<HoldoutPlan> {
    validate_research_source(input)?;
    let prepared = prepare_bounded(&input.scenario, MAX_RESEARCH_BARS)?;
    ensure!(config.train_bars >= 2 && config.test_bars >= 2
        && config.min_train_fills > 0 && config.min_train_fills <= config.train_bars
        && config.max_train_drawdown_bps <= 10_000, "Invalid holdout parameters");
    let scenario = &input.scenario;
    let train_window = scenario.warmup_bars.checked_add(config.train_bars)
        .context("Holdout training window overflow")?;
    let test_window = scenario.warmup_bars.checked_add(config.test_bars)
        .context("Holdout test window overflow")?;
    let full_count = scenario.bars.len().checked_add(config.test_bars).context("Holdout size overflow")?;
    ensure!(train_window <= MAX_BARS && test_window <= MAX_BARS
        && full_count <= MAX_RESEARCH_BARS, "Holdout window exceeds capacity");
    let start = scenario.bars.len().checked_sub(train_window)
        .context("Insufficient development bars")?;
    let last = prepared.bars.last().context("Empty development history")?;
    let holdout_start = last.close_ms.checked_add(1).context("Holdout timestamp overflow")?;
    let holdout_end = holdout_start.checked_add(
        u64::try_from(config.test_bars)?.checked_mul(interval(&scenario.timeframe)?)
            .context("Holdout time range overflow")?
    ).and_then(|end| end.checked_sub(1)).context("Holdout timestamp overflow")?;
    ensure!(DateTime::<Utc>::from_timestamp_millis(i64::try_from(holdout_end)?).is_some(),
        "Unsupported holdout timestamp");
    let mut training = scenario.clone();
    training.bars = scenario.bars[start..].to_vec();
    let (candidates, chosen) = select_training(&training, config)?;
    Ok(HoldoutPlan {
        version: 1, mode: "offline_paper_holdout_plan".into(), live_orders_enabled: false,
        source: input.source.clone(), source_id: input.source_id.clone(),
        development_archive_head: input.archive_head_sha256.clone(),
        development_range_end: input.range_end_sha256.clone(),
        development_scenario_sha256: prepared.fingerprint,
        development_bar_count: scenario.bars.len(),
        selection_start_ms: prepared.bars[start + scenario.warmup_bars].open_ms,
        selection_end_ms: last.close_ms, holdout_start_ms: holdout_start, holdout_end_ms: holdout_end,
        config, training_candidates: candidates, selected_strategy: chosen,
    })
}

/// Validate the exact retained file bytes before interpreting the plan. The
/// caller must obtain the digest independently, not from the same file.
pub fn read_holdout_plan(path: &Path, expected_sha256: &str) -> Result<HoldoutPlan> {
    ensure!(valid_digest(expected_sha256), "Invalid expected plan digest");
    ensure!(fs::symlink_metadata(path)?.file_type().is_file(), "Holdout plan requires a regular file");
    let mut bytes = Vec::new();
    fs::File::open(path)?.take(65_537).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= 65_536, "Holdout plan too large");
    ensure!(hex::encode(Sha256::digest(&bytes)) == expected_sha256, "Holdout plan digest mismatch");
    Ok(serde_json::from_slice(&bytes).context("Invalid holdout plan")?)
}

/// Recompute the pinned development prefix and freeze the chosen strategy.
/// Only that strategy is tested on exactly the next reserved bars, with
/// fresh cash and prior indicator warmup; no candidate reselection.
pub fn evaluate_holdout(input: &ArchiveResearchInput, plan: &HoldoutPlan) -> Result<HoldoutReport> {
    validate_research_source(input)?;
    let prepared = prepare_bounded(&input.scenario, MAX_RESEARCH_BARS)?;
    ensure!(input.source == plan.source && input.source_id == plan.source_id,
        "Holdout source identity mismatch");
    ensure!(plan.development_bar_count.checked_add(plan.config.test_bars) == Some(input.scenario.bars.len()),
        "Holdout input must contain exactly development and reserved test bars");
    ensure!(plan.development_bar_count >= 2 && plan.config.test_bars >= 2, "Invalid holdout plan bounds");
    // Archive manifests may legitimately extend and change their outer head.
    // Pin the original declared provenance in the recreated plan; verify the
    // complete development scenario itself against its original fingerprint.
    let mut development = input.clone();
    development.archive_head_sha256 = plan.development_archive_head.clone();
    development.range_end_sha256 = plan.development_range_end.clone();
    development.scenario.bars.truncate(plan.development_bar_count);
    ensure!(holdout_plan(&development, plan.config)? == *plan,
        "Holdout plan or development history differs");
    let first = plan.development_bar_count;
    ensure!(prepared.bars[first].open_ms == plan.holdout_start_ms
        && prepared.bars.last().context("Missing holdout bars")?.close_ms == plan.holdout_end_ms,
        "Holdout boundary differs");
    let result = if let Some(id) = &plan.selected_strategy {
        let mut testing = input.scenario.clone();
        let warmup_start = first.checked_sub(testing.warmup_bars).context("Holdout warmup underflow")?;
        testing.bars = input.scenario.bars[warmup_start..].to_vec();
        testing.strategies = vec![testing.strategies.iter().find(|candidate| &candidate.id == id)
            .context("Frozen strategy missing")?.clone()];
        Some(simulate(&testing)?.results.into_iter().next().context("Missing holdout result")?)
    } else { None };
    Ok(HoldoutReport {
        mode: "offline_paper_final_holdout", live_orders_enabled: false,
        canonical_plan_sha256: hex::encode(Sha256::digest(serde_json::to_vec(plan)?)),
        evaluation_sha256: hex::encode(Sha256::digest(serde_json::to_vec(&(plan, input))?)),
        source: input.source.clone(), source_id: input.source_id.clone(),
        archive_head_sha256: input.archive_head_sha256.clone(),
        range_end_sha256: input.range_end_sha256.clone(),
        full_scenario_sha256: prepared.fingerprint,
        development_scenario_sha256: plan.development_scenario_sha256.clone(),
        holdout_start_ms: plan.holdout_start_ms, holdout_end_ms: plan.holdout_end_ms,
        selected_strategy: plan.selected_strategy.clone(), holdout_result: result,
    })
}

/// Offline rolling research over a longer pinned data range. The source and
/// head are supplied evidence, not authenticated by Rust. No result is used
/// to enable orders or allocate real funds. Every test fold starts fresh.
pub fn archive_research(
    input: &ArchiveResearchInput, config: WalkForwardConfig,
) -> Result<ArchiveResearchReport> {
    validate_research_source(input)?;
    let research = walk_forward_bounded(&input.scenario, config, MAX_RESEARCH_BARS, MAX_RESEARCH_FOLDS)?;
    let prepared = prepare_bounded(&input.scenario, MAX_RESEARCH_BARS)?;
    let mut returns = Vec::new();
    let mut negative = 0;
    let mut flat = 0;
    let mut selection_counts = BTreeMap::new();
    let mut regimes = Vec::with_capacity(research.folds.len());
    for (index, fold) in research.folds.iter().enumerate() {
        let first = input.scenario.warmup_bars + config.train_bars + index * config.test_bars;
        let last = first + config.test_bars - 1;
        let opening = prepared.bars[first].open;
        let closing = prepared.bars[last].close;
        let direction = match closing.cmp(&opening) {
            std::cmp::Ordering::Greater => "up",
            std::cmp::Ordering::Less => "down",
            std::cmp::Ordering::Equal => "flat",
        };
        let underlying = (i128::from(closing) - i128::from(opening)) * 10_000 / i128::from(opening);
        let ret = fold.test_result.as_ref().map(|r| r.return_bps);
        if let Some(r) = &fold.test_result {
            returns.push(r.return_bps);
            match r.final_equity_atoms.cmp(&r.initial_cash_atoms) {
                std::cmp::Ordering::Less => negative += 1,
                std::cmp::Ordering::Equal => flat += 1,
                std::cmp::Ordering::Greater => {}
            }
            *selection_counts.entry(r.id.clone()).or_insert(0) += 1;
        }
        regimes.push(RegimeFold {
            fold: fold.fold, realized_market_direction: direction,
            underlying_price_change_bps: underlying, selected_strategy: fold.selected_strategy.clone(),
            strategy_return_bps: ret,
        });
    }
    returns.sort_unstable();
    let median = if returns.is_empty() { None } else {
        let mid = returns.len() / 2;
        Some(if returns.len() % 2 == 1 { returns[mid] } else {
            returns[mid - 1].checked_add(returns[mid]).context("Median return overflow")? / 2
        })
    };
    Ok(ArchiveResearchReport {
        mode: "offline_paper_archive_research", live_orders_enabled: false,
        source: input.source.clone(), source_id: input.source_id.clone(),
        archive_head_sha256: input.archive_head_sha256.clone(),
        range_end_sha256: input.range_end_sha256.clone(),
        research_sha256: hex::encode(Sha256::digest(serde_json::to_vec(&(input, config))?)),
        input_bar_count: input.scenario.bars.len(), max_bar_count: MAX_RESEARCH_BARS,
        max_fold_count: MAX_RESEARCH_FOLDS,
        window_start_ms: prepared.bars[0].open_ms,
        window_end_ms: prepared.bars.last().context("Empty archive research")?.close_ms,
        worst_test_return_bps: returns.first().copied(), median_test_return_bps: median,
        negative_test_folds: negative, flat_test_folds: flat, selection_counts,
        market_regimes: regimes, research,
    })
}

/// Compute every strategy before touching any destination. Independent accounts
/// are not cross-file atomic; reruns verify exact histories in existing output
/// files and create only missing accounts. A mismatched or partial DB is never
/// silently reset. Use a trusted output directory, with exclusive experiment ownership.
pub async fn persist(input: &ReplayInput, directory: &Path) -> Result<ReplayReport> {
    let (report, runs) = experiment(input)?;
    ensure!(fs::symlink_metadata(directory)?.file_type().is_dir(), "Replay output directory must already exist");
    // Validate all existing outputs before creating missing accounts.
    for run in &runs {
        let path = directory.join(format!("paper-{}.sqlite", run.report.id));
        match fs::symlink_metadata(&path) {
            Ok(_) => {
                let id = format!("replay-{}-{}", report.scenario_sha256, run.report.id);
                let store = PaperStore::open(&path, &id, input.account.clone()).await?;
                store.verify_replay(&run.ledger).await?;
                store.close().await;
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    for run in runs {
        let path = directory.join(format!("paper-{}.sqlite", run.report.id));
        match fs::symlink_metadata(&path) {
            Ok(_) => {
                let id = format!("replay-{}-{}", report.scenario_sha256, run.report.id);
                let store = PaperStore::open(&path, &id, input.account.clone()).await?;
                store.verify_replay(&run.ledger).await?;
                store.close().await;
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                let id = format!("replay-{}-{}", report.scenario_sha256, run.report.id);
                let expected = run.ledger.clone();
                let store = PaperStore::persist_replay(&path, &id, run.ledger).await?;
                store.verify_replay(&expected).await?;
                store.close().await;
            }
            Err(error) => return Err(error.into()),
        }
    }
    Ok(report)
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct AuditedAccount {
    pub strategy_id: String,
    pub checkpoint: JournalCheckpoint,
    pub remaining_event_capacity: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct AuditReport {
    pub mode: &'static str,
    pub live_orders_enabled: bool,
    pub verification: &'static str,
    pub replay: ReplayReport,
    pub accounts: Vec<AuditedAccount>,
}

/// Recompute the experiment and verify every expected SQLite account read-only.
/// Missing accounts or mismatched histories prevent a successful report.
/// Independent account snapshots are not a cross-database transaction.
pub async fn audit_persisted(input: &ReplayInput, directory: &Path) -> Result<AuditReport> {
    let (report, runs) = experiment(input)?;
    ensure!(fs::symlink_metadata(directory)?.file_type().is_dir(), "Replay directory must already exist");
    let mut accounts = Vec::with_capacity(runs.len());
    for run in &runs {
        let path = directory.join(format!("paper-{}.sqlite", run.report.id));
        let id = format!("replay-{}-{}", report.scenario_sha256, run.report.id);
        let store = PaperStore::open_read_only(&path, &id, input.account.clone()).await?;
        let verified = store.verify_replay(&run.ledger).await?;
        store.close().await;
        accounts.push(AuditedAccount {
            strategy_id: run.report.id.clone(),
            remaining_event_capacity: MAX_EVENTS - verified.head.sequence,
            checkpoint: JournalCheckpoint { ledger_id: id, head: verified.head },
        });
    }
    Ok(AuditReport {
        mode: "offline_paper_replay_audit",
        live_orders_enabled: false,
        verification: "exact_replay_and_persisted_account_history",
        replay: report,
        accounts,
    })
}

pub fn audit_html(report: &AuditReport) -> Result<String> {
    let mut out = html(&report.replay)?;
    let suffix = "</body></html>";
    ensure!(out.ends_with(suffix), "Unexpected replay HTML boundary");
    out.truncate(out.len() - suffix.len());
    out.push_str("<article class=\"scroll\"><h2>Verified persisted accounts</h2><p>Read-only historical audit. No live orders. No current-market health claim.</p><table><thead><tr><th>Strategy</th><th>Verified event count</th><th>Remaining capacity</th><th>Checkpoint SHA-256</th></tr></thead><tbody>");
    for account in &report.accounts {
        write!(out, "<tr><td>{}</td><td>{}</td><td>{}</td><td><code>{}</code></td></tr>",
            escape(&account.strategy_id), account.checkpoint.head.sequence,
            account.remaining_event_capacity, escape(&account.checkpoint.head.hash))?;
    }
    out.push_str("</tbody></table></article></body></html>");
    Ok(out)
}


#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ForwardInput {
    pub version: u32,
    /// Caller-supplied provenance. The local collector verifies its own archive.
    /// The Rust engine does not authenticate an exchange or an archive digest.
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    /// Optional independently retained floors; not part of the session ID.
    #[serde(default)]
    pub trusted_checkpoints: Vec<JournalCheckpoint>,
    pub scenario: ReplayInput,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ForwardMode {
    Initialize,
    Advance,
    Audit,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ForwardReport {
    pub mode: &'static str,
    pub max_event_count: i64,
    pub live_orders_enabled: bool,
    pub source: String,
    pub source_id: String,
    pub archive_head_sha256: String,
    pub session_sha256: String,
    pub input_bar_count: usize,
    pub max_bar_count: usize,
    pub replay: ReplayReport,
    pub accounts: Vec<AuditedAccount>,
}

pub fn read_forward_input(path: &Path) -> Result<ForwardInput> {
    ensure!(fs::metadata(path)?.is_file(), "Forward input must be a regular file");
    let mut bytes = Vec::new();
    fs::File::open(path)?.take(MAX_FORWARD_INPUT_BYTES + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= MAX_FORWARD_INPUT_BYTES, "Forward input too large");
    Ok(serde_json::from_slice(&bytes).context("Invalid forward scenario")?)
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

fn forward_session(input: &ForwardInput) -> Result<String> {
    ensure!(input.version == 1, "Unsupported forward input version");
    ensure!(
        matches!(input.source.as_str(), "binance-spot-public-utc-v1" | "synthetic-fixture-v1"),
        "Unsupported forward input source"
    );
    ensure!(valid_digest(&input.source_id) && valid_digest(&input.archive_head_sha256), "Invalid forward provenance digest");
    let first = input.scenario.bars.first().context("Missing forward start bar")?.open_ms;
    let mut fixed = input.scenario.clone();
    fixed.bars.clear();
    // All parameters, candidate identities, units, source identity and fixed
    // start are immutable across extensions. Only the bar suffix may grow.
    Ok(hex::encode(Sha256::digest(serde_json::to_vec(&(
        "paper-forward-session-v1", &input.source, &input.source_id, first, fixed,
    ))?)))
}

/// Storage is an explicit operational choice, not a strategy parameter.
/// v1 and partitioned copies must never be operated simultaneously.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ForwardStorage { Sqlite, Partitioned }

impl ForwardStorage {
    fn bar_limit(self) -> usize { match self {
        Self::Sqlite => MAX_FORWARD_BARS, Self::Partitioned => MAX_PARTITION_FORWARD_BARS,
    }}
    fn event_limit(self) -> i64 { match self {
        Self::Sqlite => MAX_EVENTS, Self::Partitioned => MAX_PARTITION_EVENTS,
    }}
    fn path(self, directory: &Path, id: &str) -> std::path::PathBuf { match self {
        Self::Sqlite => forward_path(directory, id),
        Self::Partitioned => directory.join(format!("forward-{id}.partition")),
    }}
}

fn forward_path(directory: &Path, id: &str) -> std::path::PathBuf {
    directory.join(format!("forward-{id}.sqlite"))
}

fn sealed_at(ledger: &PaperLedger, count: usize) -> bool {
    count.checked_sub(1).and_then(|index| ledger.journal().get(index))
        .is_some_and(|event| matches!(&event.action, Action::SealReplayBar { .. }))
}

async fn preflight_forward(
    input: &ForwardInput, directory: &Path, session: &str, runs: &[Run], mode: ForwardMode,
    storage: ForwardStorage,
) -> Result<Vec<JournalCheckpoint>> {
    let mut checkpoints = Vec::with_capacity(runs.len());
    if mode == ForwardMode::Initialize {
        ensure!(input.trusted_checkpoints.is_empty(), "New session cannot have previous checkpoints");
        ensure!(fs::read_dir(directory)?.next().is_none(), "Forward initialization requires an empty dedicated directory");
        return Ok(checkpoints);
    }
    let floors = &input.trusted_checkpoints;
    ensure!(floors.is_empty() || floors.len() == runs.len(), "Incomplete forward checkpoint set");
    let mut identities = BTreeSet::new();
    for floor in floors {
        ensure!(identities.insert(floor.ledger_id.as_str()), "Duplicate forward checkpoint");
    }
    // Refuse an ambiguous mixed-backend directory rather than choosing a copy.
    for run in runs {
        let alternate = match storage { ForwardStorage::Sqlite => ForwardStorage::Partitioned,
            ForwardStorage::Partitioned => ForwardStorage::Sqlite };
        match fs::symlink_metadata(alternate.path(directory, &run.report.id)) {
            Ok(_) => anyhow::bail!("Mixed forward storage backends"),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        let id = format!("forward-{session}-{}", run.report.id);
        let path = storage.path(directory, &run.report.id);
        let floor = if floors.is_empty() { None } else {
            Some(floors.iter().find(|floor| floor.ledger_id == id).context("Missing trusted forward checkpoint")?)
        };
        let head = match storage {
            ForwardStorage::Sqlite => {
                let store = if let Some(floor) = floor {
                    PaperStore::open_read_only_with_checkpoint(&path, &id, input.scenario.account.clone(), floor.clone()).await?
                } else {
                    PaperStore::open_read_only(&path, &id, input.scenario.account.clone()).await?
                };
                let verified = store.verify_replay_prefix(&run.ledger).await?;
                store.close().await;
                verified.head
            }
            ForwardStorage::Partitioned => {
                PartitionedPaperStore::verify_replay_prefix(&path, &id, &run.ledger, floor, mode == ForwardMode::Audit)
                    .await?.receipt.checkpoint.head
            }
        };
        let count = usize::try_from(head.sequence)?;
        ensure!(sealed_at(&run.ledger, count), "Forward history does not end at a verified bar boundary");
        if mode == ForwardMode::Audit {
            ensure!(count == run.ledger.journal().len(), "Forward account is behind input");
        }
        checkpoints.push(JournalCheckpoint { ledger_id: id, head });
    }
    Ok(checkpoints)
}

/// Partition appends never commit a partial bar. On interruption the last
/// complete prefix is recoverable through independent replay.
async fn append_partitioned(
    writer: &mut PartitionedPaperStore, mut head: JournalCheckpoint, events: &[JournalEvent],
) -> Result<JournalCheckpoint> {
    let mut start = 0;
    while start < events.len() {
        let limit = (start + SEGMENT_EVENTS).min(events.len());
        let last = events[start..limit].iter().rposition(|event|
            matches!(&event.action, Action::SealReplayBar { .. }))
            .context("Complete bar exceeds partition append capacity")?;
        let end = start + last + 1;
        head = writer.append(&head, &events[start..end]).await?.batch_end;
        start = end;
    }
    Ok(head)
}

/// Extend an existing bounded offline experiment from a fixed start to a
/// later verified bar prefix. Recompute strategy state from original history
/// (including unresolved delayed signals); append ONLY complete bar groups.
/// All input and existing accounts are validated before writing. Each account
/// has its own transaction history, so use exclusive directory ownership.
/// This is not a cross-account atomic commit or a real-time broker service.
pub async fn forward(
    input: &ForwardInput, directory: &Path, mode: ForwardMode,
) -> Result<ForwardReport> {
    forward_with_storage(input, directory, mode, ForwardStorage::Sqlite).await
}

pub async fn forward_with_storage(
    input: &ForwardInput, directory: &Path, mode: ForwardMode, storage: ForwardStorage,
) -> Result<ForwardReport> {
    let session = forward_session(input)?;
    let (replay, runs) = experiment_bounded(&input.scenario, true, storage.bar_limit(), storage.event_limit())?;
    ensure!(fs::symlink_metadata(directory)?.file_type().is_dir(), "Forward directory must already exist");
    let checkpoints = preflight_forward(input, directory, &session, &runs, mode, storage).await?;
    for (index, run) in runs.iter().enumerate() {
        let id = format!("forward-{session}-{}", run.report.id);
        let path = storage.path(directory, &run.report.id);
        match (storage, mode) {
            (ForwardStorage::Sqlite, ForwardMode::Initialize) => {
                let store = PaperStore::persist_replay(&path, &id, run.ledger.clone()).await?;
                store.close().await;
            }
            (ForwardStorage::Sqlite, ForwardMode::Advance) => {
                let checkpoint = checkpoints[index].clone();
                let store = PaperStore::open_with_checkpoint(&path, &id,
                    input.scenario.account.clone(), checkpoint.clone()).await?;
                store.extend_verified_replay(&checkpoint, &run.ledger).await?;
                store.close().await;
            }
            (ForwardStorage::Partitioned, ForwardMode::Initialize) => {
                let mut store = PartitionedPaperStore::create(&path, &id, input.scenario.account.clone()).await?;
                let head = store.checked_state().await?.receipt.checkpoint;
                append_partitioned(&mut store, head, run.ledger.journal()).await?;
                store.close().await;
            }
            (ForwardStorage::Partitioned, ForwardMode::Advance) => {
                let checkpoint = checkpoints[index].clone();
                let mut store = PartitionedPaperStore::open(&path, input.scenario.account.clone(), checkpoint.clone()).await?;
                let state = store.checked_state().await?;
                ensure!(state.receipt.checkpoint == checkpoint, "Partition changed since preflight");
                let start = usize::try_from(checkpoint.head.sequence)?;
                append_partitioned(&mut store, checkpoint, &run.ledger.journal()[start..]).await?;
                store.close().await;
            }
            (_, ForwardMode::Audit) => {}
        }
    }
    let mut accounts = Vec::with_capacity(runs.len());
    for run in &runs {
        let id = format!("forward-{session}-{}", run.report.id);
        let path = storage.path(directory, &run.report.id);
        let floor = input.trusted_checkpoints.iter().find(|floor| floor.ledger_id == id);
        let head = match storage {
            ForwardStorage::Sqlite => {
                let store = if let Some(floor) = floor {
                    PaperStore::open_read_only_with_checkpoint(&path, &id,
                        input.scenario.account.clone(), floor.clone()).await?
                } else {
                    PaperStore::open_read_only(&path, &id, input.scenario.account.clone()).await?
                };
                let verified = store.verify_replay(&run.ledger).await?;
                store.close().await;
                verified.head
            }
            ForwardStorage::Partitioned => {
                PartitionedPaperStore::verify_replay_prefix(&path, &id, &run.ledger, floor, true)
                    .await?.receipt.checkpoint.head
            }
        };
        accounts.push(AuditedAccount {
            strategy_id: run.report.id.clone(),
            remaining_event_capacity: storage.event_limit() - head.sequence,
            checkpoint: JournalCheckpoint { ledger_id: id, head },
        });
    }
    Ok(ForwardReport {
        mode: "offline_paper_forward", max_event_count: storage.event_limit(), live_orders_enabled: false,
        source: input.source.clone(), source_id: input.source_id.clone(),
        archive_head_sha256: input.archive_head_sha256.clone(), session_sha256: session,
        input_bar_count: input.scenario.bars.len(), max_bar_count: storage.bar_limit(),
        replay, accounts,
    })
}

enum StreamWriter {
    Sqlite(IncrementalPaperWriter),
    Partitioned(PartitionedPaperStore),
}

impl StreamWriter {
    async fn checked_state(&mut self) -> Result<(JournalCheckpoint, super::paper_ledger::AccountSnapshot)> {
        match self {
            Self::Sqlite(writer) => {
                let state = writer.checked_state().await?;
                Ok((state.checkpoint, state.account))
            }
            Self::Partitioned(writer) => {
                let state = writer.checked_state().await?;
                Ok((state.receipt.checkpoint, state.account))
            }
        }
    }

    async fn append(&mut self, checkpoint: JournalCheckpoint, events: &[JournalEvent]) -> Result<JournalCheckpoint> {
        match self {
            Self::Sqlite(writer) => Ok(writer.append(&checkpoint, events).await?.current_head),
            Self::Partitioned(writer) => append_partitioned(writer, checkpoint, events).await,
        }
    }

    async fn close(self) { match self {
        Self::Sqlite(writer) => writer.close().await,
        Self::Partitioned(writer) => writer.close().await,
    }}
}

struct StreamAccount {
    runner: ReplayRunner,
    writer: StreamWriter,
    checkpoint: JournalCheckpoint,
}

/// A connection-pinned, bounded offline paper session. After the initial
/// full verified reconstruction, only new candles advance strategy state and
/// only new economic events are appended. Each input still supplies and
/// validates the exact full bar prefix. No broker or network integration.
pub struct ForwardStream {
    storage: ForwardStorage,
    session: String,
    bars: Vec<ReplayBar>,
    archive_head: String,
    accounts: Vec<StreamAccount>,
    poisoned: bool,
}

impl ForwardStream {
    /// Full verification on process startup or restart; reuse existing
    /// forward recovery semantics. No cached disk state is trusted.
    pub async fn start(
        input: &ForwardInput, directory: &Path, initialize: bool,
    ) -> Result<(Self, ForwardReport)> {
        Self::start_with_storage(input, directory, initialize, ForwardStorage::Sqlite).await
    }

    pub async fn start_with_storage(
        input: &ForwardInput, directory: &Path, initialize: bool, storage: ForwardStorage,
    ) -> Result<(Self, ForwardReport)> {
        let mode = if initialize { ForwardMode::Initialize } else { ForwardMode::Advance };
        let report = forward_with_storage(input, directory, mode, storage).await?;
        let prepared = prepare_bounded(&input.scenario, storage.bar_limit())?;
        let mut accounts = Vec::with_capacity(report.accounts.len());
        for (index, spec) in input.scenario.strategies.iter().enumerate() {
            let mut runner = ReplayRunner::new(&input.scenario, &prepared, spec)?;
            runner.consume(&input.scenario, &prepared, true, storage.event_limit())?;
            ensure!(runner.report(&input.scenario, &spec.id, true, storage.event_limit())? == report.replay.results[index],
                "Initial incremental strategy reconstruction differs");
            let checkpoint = report.accounts[index].checkpoint.clone();
            let path = storage.path(directory, &spec.id);
            let mut writer = match storage {
                ForwardStorage::Sqlite => StreamWriter::Sqlite(PaperStore::open_with_checkpoint(
                    &path, &checkpoint.ledger_id, input.scenario.account.clone(), checkpoint.clone())
                    .await?.into_incremental().await?),
                ForwardStorage::Partitioned => StreamWriter::Partitioned(PartitionedPaperStore::open(
                    &path, input.scenario.account.clone(), checkpoint.clone()).await?),
            };
            let (verified_head, account) = writer.checked_state().await?;
            ensure!(verified_head == checkpoint && account == runner.ledger.snapshot()?,
                "Initial incremental account reconstruction differs");
            accounts.push(StreamAccount { runner, writer, checkpoint });
        }
        Ok((Self {
            storage, session: report.session_sha256.clone(), bars: input.scenario.bars.clone(),
            archive_head: input.archive_head_sha256.clone(), accounts, poisoned: false,
        }, report))
    }

    /// Any failed/canceled advance invalidates this session. The caller must
    /// stop and reopen via the full deterministic path; never silently reset.
    pub async fn advance(&mut self, input: &ForwardInput) -> Result<ForwardReport> {
        ensure!(!self.poisoned, "Forward stream invalidated; reopen and audit");
        self.poisoned = true;
        let report = self.advance_inner(input).await?;
        self.poisoned = false;
        Ok(report)
    }

    async fn advance_inner(&mut self, input: &ForwardInput) -> Result<ForwardReport> {
        ensure!(forward_session(input)? == self.session, "Forward stream session changed");
        ensure!(input.scenario.bars.starts_with(&self.bars), "Forward stream input prefix changed or regressed");
        if input.scenario.bars.len() == self.bars.len() {
            ensure!(input.archive_head_sha256 == self.archive_head, "Forward stream archive head changed without new bars");
        }
        // The supervisor supplies exactly the last successful report's floors.
        // A restarted process may use older prefix floors through start().
        if !input.trusted_checkpoints.is_empty() {
            ensure!(input.trusted_checkpoints.len() == self.accounts.len()
                && self.accounts.iter().all(|account| input.trusted_checkpoints.contains(&account.checkpoint)),
                "Forward stream checkpoint set differs from previous report");
        }
        let prepared = prepare_bounded(&input.scenario, self.storage.bar_limit())?;
        // Verify every account before advancing any strategy or writing events.
        for account in &mut self.accounts {
            let (head, snapshot) = account.writer.checked_state().await?;
            ensure!(head == account.checkpoint
                && snapshot == account.runner.ledger.snapshot()?,
                "Forward stream account changed before advance");
        }
        let mut results = Vec::with_capacity(self.accounts.len());
        // All candidates must validate the entire suffix before any DB changes.
        for (account, spec) in self.accounts.iter_mut().zip(&input.scenario.strategies) {
            account.runner.consume(&input.scenario, &prepared, true, self.storage.event_limit())?;
            results.push(account.runner.report(&input.scenario, &spec.id, true, self.storage.event_limit())?);
        }
        let mut accounts = Vec::with_capacity(self.accounts.len());
        for (account, spec) in self.accounts.iter_mut().zip(&input.scenario.strategies) {
            let previous = usize::try_from(account.checkpoint.head.sequence)?;
            let suffix = account.runner.ledger.journal().get(previous..)
                .context("Forward stream journal regressed")?;
            if !suffix.is_empty() {
                account.checkpoint = account.writer.append(account.checkpoint.clone(), suffix).await?;
            }
            let (head, snapshot) = account.writer.checked_state().await?;
            ensure!(head == account.checkpoint
                && snapshot == account.runner.ledger.snapshot()?,
                "Forward stream committed account differs");
            accounts.push(AuditedAccount {
                strategy_id: spec.id.clone(), checkpoint: account.checkpoint.clone(),
                remaining_event_capacity: self.storage.event_limit() - account.checkpoint.head.sequence,
            });
        }
        let replay = ReplayReport {
            mode: "offline_paper_forward_reconstruction", scenario_sha256: prepared.fingerprint,
            base_asset: input.scenario.market.base_asset.clone(),
            quote_asset: input.scenario.account.quote_asset.clone(),
            quote_scale: input.scenario.quote_scale,
            evaluation_start_ms: prepared.bars[input.scenario.warmup_bars].open_ms,
            evaluation_end_ms: prepared.bars.last().context("Empty forward input")?.close_ms,
            warmup_bars: input.scenario.warmup_bars, results,
        };
        self.bars = input.scenario.bars.clone();
        self.archive_head = input.archive_head_sha256.clone();
        Ok(ForwardReport {
            mode: "offline_paper_forward", max_event_count: self.storage.event_limit(), live_orders_enabled: false,
            source: input.source.clone(), source_id: input.source_id.clone(),
            archive_head_sha256: input.archive_head_sha256.clone(), session_sha256: self.session.clone(),
            input_bar_count: self.bars.len(), max_bar_count: self.storage.bar_limit(), replay, accounts,
        })
    }

    pub async fn close(self) {
        for account in self.accounts { account.writer.close().await; }
    }
}

/// Fixed local NDJSON protocol: one bounded complete ForwardInput per line,
/// one compact ForwardReport per accepted line. An invalid request terminates
/// the process. Only the first request may initialize a new directory.
pub async fn run_forward_stream<R: BufRead, W: Write>(
    directory: &Path, initialize: bool, reader: R, writer: W,
) -> Result<()> {
    run_forward_stream_with_storage(directory, initialize, reader, writer, ForwardStorage::Sqlite).await
}

pub async fn run_forward_stream_with_storage<R: BufRead, W: Write>(
    directory: &Path, initialize: bool, mut reader: R, mut writer: W, storage: ForwardStorage,
) -> Result<()> {
    let mut stream: Option<ForwardStream> = None;
    let result: Result<()> = async {
        loop {
            let mut line = Vec::new();
            let count = (&mut reader).take(MAX_FORWARD_INPUT_BYTES + 2).read_until(b'\n', &mut line)?;
            if count == 0 { break; }
            ensure!(line.last() == Some(&b'\n') && line.len() as u64 <= MAX_FORWARD_INPUT_BYTES + 1,
                "Invalid or oversized forward stream request");
            let input: ForwardInput = serde_json::from_slice(&line).context("Invalid forward stream input")?;
            let report = if let Some(active) = &mut stream {
                active.advance(&input).await?
            } else {
                let (active, report) = ForwardStream::start_with_storage(&input, directory, initialize, storage).await?;
                stream = Some(active);
                report
            };
            serde_json::to_writer(&mut writer, &report)?;
            writer.write_all(b"\n")?;
            writer.flush()?;
        }
        Ok(())
    }.await;
    if let Some(active) = stream { active.close().await; }
    result
}

pub fn forward_html(report: &ForwardReport) -> Result<String> {
    let mut out = audit_html(&AuditReport {
        mode: "offline_paper_forward_audit", live_orders_enabled: false,
        verification: "exact_replay_and_persisted_account_history",
        replay: report.replay.clone(), accounts: report.accounts.clone(),
    })?;
    let suffix = "</body></html>";
    ensure!(out.ends_with(suffix), "Unexpected report HTML boundary");
    out.truncate(out.len() - suffix.len());
    write!(out, "<article><h2>Verified forward reconstruction</h2><p>Historical closed-bar simulation; not live fills or a real-time health claim.</p><p>Source: {} · Bars: {} / {}</p><small>Session SHA-256: <code>{}</code></small><p><small>Supplied archive head: <code>{}</code></small></p></article></body></html>",
        escape(&report.source), report.input_bar_count, report.max_bar_count,
        escape(&report.session_sha256), escape(&report.archive_head_sha256))?;
    Ok(out)
}

fn escape(value: &str) -> String {
    value.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;")
        .replace('"', "&quot;").replace('\'', "&#39;")
}

/// Self-contained static report, no JavaScript, remote fonts or external assets.
pub fn html(report: &ReplayReport) -> Result<String> {
    let mut out = String::from("<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><title>Paper replay report</title><style>body{font:15px system-ui,sans-serif;max-width:1100px;margin:40px auto;padding:0 20px;color:#182235;background:#f7f8fa}article{background:white;border:1px solid #dbe1e8;border-radius:12px;padding:20px;margin:16px 0}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px;border-bottom:1px solid #e5e7eb;font-variant-numeric:tabular-nums}small{color:#536175}svg{width:100%;height:100px}code{overflow-wrap:anywhere}.scroll{overflow:auto}</style><body><h1>Offline paper replay</h1><p>Historical simulation only. No broker executions or live return claims.</p>");
    write!(out, "<p>{}/{} · quote scale {} · evaluation {}–{} ms UTC · warmup {} bars</p><small>Scenario SHA-256: <code>{}</code></small>",
        escape(&report.base_asset), escape(&report.quote_asset), report.quote_scale,
        report.evaluation_start_ms, report.evaluation_end_ms, report.warmup_bars, escape(&report.scenario_sha256))?;
    out.push_str("<article class=\"scroll\"><h2>Independent strategy comparison</h2><table><thead><tr><th>Strategy</th><th>Final equity (atoms)</th><th>Return (bps)</th><th>Drawdown (bps)</th><th>Fees (atoms)</th><th>Fills</th><th>Buy halt</th></tr></thead><tbody>");
    for r in &report.results {
        write!(out, "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>",
            escape(&r.id), r.final_equity_atoms, r.return_bps, r.max_sampled_drawdown_bps, r.fees_atoms, r.fills, r.buys_halted)?;
    }
    out.push_str("</tbody></table></article>");
    for r in &report.results {
        write!(out, "<article><h2>{}</h2><p>Realized P&amp;L: {} atoms · Unrealized P&amp;L: {} atoms · Open lots: {}</p>",
            escape(&r.id), r.realized_pnl_atoms, r.unrealized_pnl_atoms, r.remaining_lots)?;
        if !r.equity_curve.is_empty() {
            let min = r.equity_curve.iter().map(|p| p.equity_atoms).min().unwrap_or(0);
            let max = r.equity_curve.iter().map(|p| p.equity_atoms).max().unwrap_or(min);
            out.push_str("<svg role=\"img\" aria-label=\"Close-sampled equity curve\" viewBox=\"0 0 600 100\" preserveAspectRatio=\"none\"><polyline fill=\"none\" stroke=\"#2563eb\" stroke-width=\"2\" vector-effect=\"non-scaling-stroke\" points=\"");
            for (index, p) in r.equity_curve.iter().enumerate() {
                let x = index as f64 * 600.0 / r.equity_curve.len().saturating_sub(1).max(1) as f64;
                let y = 95.0 - (p.equity_atoms - min) as f64 * 90.0 / (max - min).max(1) as f64;
                write!(out, "{x:.2},{y:.2} ")?;
            }
            write!(out, "\"/></svg><small>Close samples, min {} / max {} atoms. Scale is local to this chart.</small>", min, max)?;
        }
        out.push_str("<div class=\"scroll\"><table><thead><tr><th>Signal ms</th><th>Open ms</th><th>Side</th><th>Requested / filled lots</th><th>Price (atoms/lot)</th><th>Fee</th><th>Outcome</th></tr></thead><tbody>");
        for a in &r.attempts {
            write!(out, "<tr><td>{}</td><td>{}</td><td>{:?}</td><td>{} / {}</td><td>{}</td><td>{}</td><td>{:?}</td></tr>",
                a.signal_ms, a.execution_ms.map_or_else(|| "—".into(), |v| v.to_string()), a.side,
                a.requested_lots, a.filled_lots, a.fill_price_atoms_per_lot.map_or_else(|| "—".into(), |v| v.to_string()), a.fee_atoms, a.status)?;
        }
        out.push_str("</tbody></table></div></article>");
    }
    out.push_str("<p><small>Next/delayed opening marks; previous closed-bar volume proxy; IOC residual cancellation; sampled drawdown. Unclosed inventory is marked, not force-liquidated. Not a live dashboard or statistical proof of profitability.</small></p></body></html>");
    Ok(out)
}
