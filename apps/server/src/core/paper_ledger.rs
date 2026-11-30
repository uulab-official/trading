//! Deterministic, long-only paper accounting. No market data, broker, or clock access.
//!
//! Quantities are whole lots and prices/fees/cash are whole quote atoms. A caller
//! must perform exact unit conversion before submitting events. Never interpret
//! an accepted simulated fill as a broker execution.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use super::paper_risk::{RiskError, RiskObservation, RiskPolicy, RiskSnapshot, RiskTracker};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LedgerError {
    InvalidInput,
    ArithmeticOverflow,
    InsufficientCash,
    InsufficientLots,
    RiskLimit,
    BuysHalted,
    UnknownOrder,
    OrderIdConflict,
    EventIdConflict,
    DuplicateReplayEvent,
    ClosedOrder,
    FillOutsideTerms,
    RiskNotConfigured,
    RiskAlreadyConfigured,
    RiskObservationRequired,
    Risk(RiskError),
}

impl fmt::Display for LedgerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}

impl std::error::Error for LedgerError {}

impl From<RiskError> for LedgerError {
    fn from(error: RiskError) -> Self { Self::Risk(error) }
}

type Result<T> = std::result::Result<T, LedgerError>;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PaperConfig {
    pub quote_asset: String,
    pub initial_cash: u64,
    /// Maximum buy reservation (gross at limit plus fee cap).
    pub max_order_cost: u64,
    /// Maximum cost basis plus outstanding buy reservations for one base asset.
    pub max_asset_cost: u64,
    /// Includes held assets and pending buys for not-yet-held assets.
    pub max_assets: usize,
    /// Session-wide net realized loss in quote atoms. Reaching it latches a halt.
    pub max_realized_loss: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Side {
    Buy,
    Sell,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Open,
    PartiallyFilled,
    Filled,
    Canceled,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OrderTerms {
    pub order_id: String,
    /// Canonical uppercase base asset; account quote asset is fixed.
    pub asset: String,
    pub side: Side,
    pub lots: u64,
    /// Maximum buy price / minimum sell price in quote atoms per lot.
    pub limit_price: u64,
    /// Maximum TOTAL quote fee across all fills for this order.
    pub max_fee: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PaperOrder {
    pub terms: OrderTerms,
    pub filled_lots: u64,
    pub paid_fee: u64,
    pub status: Status,
}

impl PaperOrder {
    fn is_open(&self) -> bool {
        matches!(self.status, Status::Open | Status::PartiallyFilled)
    }

    fn remaining(&self) -> u64 {
        self.terms.lots - self.filled_lots
    }

    fn buy_reservation(&self) -> Result<u64> {
        if self.is_open() && self.terms.side == Side::Buy {
            add(
                mul(self.remaining(), self.terms.limit_price)?,
                self.terms.max_fee - self.paid_fee,
            )
        } else {
            Ok(0)
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Holding {
    pub lots: u64,
    /// Includes buy fees; proportional integer allocation on partial sells.
    pub cost_basis: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Action {
    Submit(OrderTerms),
    Fill {
        order_id: String,
        lots: u64,
        price: u64,
        fee: u64,
    },
    Cancel {
        order_id: String,
    },
    /// Sticky; cancels all open buys but leaves inventory-reducing sells allowed.
    HaltBuys,
    /// Optional risk policy must be the first event in a fresh paper account.
    ConfigureRisk(RiskPolicy),
    /// Record a valid market observation and atomically halt buys on breach.
    ObserveRisk(RiskObservation),
    /// Non-economic marker used only by deterministic forward replay. It binds
    /// an input bar, including warmup and volume, to the journal history.
    /// The replay caller must independently verify the marker's actual input.
    SealReplayBar { open_ms: u64, sha256: String },
    /// A simulated buy must be assessed before and after reservation.
    GuardedSubmit { terms: OrderTerms, observation: RiskObservation },
    /// A simulated buy fill must be assessed before and after accounting.
    GuardedFill {
        order_id: String,
        lots: u64,
        price: u64,
        fee: u64,
        observation: RiskObservation,
    },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JournalEvent {
    pub event_id: String,
    pub action: Action,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ApplyOutcome {
    Applied,
    Duplicate,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AccountSnapshot {
    pub cash: u64,
    pub reserved_cash: u64,
    pub available_cash: u64,
    pub realized_pnl: i128,
    pub buys_halted: bool,
    pub holdings: BTreeMap<String, Holding>,
    pub orders: BTreeMap<String, PaperOrder>,
    pub risk: Option<RiskSnapshot>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct State {
    cash: u64,
    realized_pnl: i128,
    buys_halted: bool,
    holdings: BTreeMap<String, Holding>,
    orders: BTreeMap<String, PaperOrder>,
    risk: Option<RiskTracker>,
}

/// An internal staged append, based on an already verified in-memory ledger.
pub(crate) struct PreparedAppend {
    base_len: usize,
    state: State,
    events: Vec<JournalEvent>,
    closed_orders: BTreeMap<String, PaperOrder>,
}

/// Only this type owns mutable accounting state. Serialize access externally if
/// shared across tasks. Journal replay is deterministic; disk durability is
/// deliberately outside this in-memory module.
#[derive(Debug, Clone)]
pub struct PaperLedger {
    config: PaperConfig,
    state: State,
    journal: Vec<JournalEvent>,
    seen: BTreeMap<String, usize>,
    // Completed orders remain immutable, addressable and visible in full snapshots.
    closed_orders: BTreeMap<String, PaperOrder>,
}

fn add(left: u64, right: u64) -> Result<u64> {
    left.checked_add(right)
        .ok_or(LedgerError::ArithmeticOverflow)
}

fn mul(left: u64, right: u64) -> Result<u64> {
    left.checked_mul(right)
        .ok_or(LedgerError::ArithmeticOverflow)
}

fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.' | b':'))
}

fn valid_asset(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 32
        && value.bytes().all(|c| c.is_ascii_uppercase() || c.is_ascii_digit())
}

impl PaperLedger {
    pub fn new(config: PaperConfig) -> Result<Self> {
        if !valid_asset(&config.quote_asset)
            || config.initial_cash == 0
            || config.max_order_cost == 0
            || config.max_asset_cost == 0
            || config.max_assets == 0
            || config.max_realized_loss == 0
        {
            return Err(LedgerError::InvalidInput);
        }
        Ok(Self {
            state: State {
                cash: config.initial_cash,
                realized_pnl: 0,
                buys_halted: false,
                holdings: BTreeMap::new(),
                orders: BTreeMap::new(),
                risk: None,
            },
            config,
            journal: Vec::new(),
            seen: BTreeMap::new(),
            closed_orders: BTreeMap::new(),
        })
    }

    pub fn config(&self) -> &PaperConfig {
        &self.config
    }

    pub fn journal(&self) -> &[JournalEvent] {
        &self.journal
    }

    /// Full historical account view, including every completed order.
    pub fn snapshot(&self) -> Result<AccountSnapshot> {
        let mut snapshot = self.state.snapshot()?;
        snapshot.orders.extend(self.closed_orders.clone());
        Ok(snapshot)
    }

    /// Internal economic view. Closed orders carry no reservations or risk.
    /// Do not expose this as a complete historical account snapshot.
    pub(crate) fn active_snapshot(&self) -> Result<AccountSnapshot> {
        self.state.snapshot()
    }

    pub fn available_lots(&self, asset: &str) -> Result<u64> {
        self.state.available_lots(asset)
    }

    /// An exact retry is a no-op; a reused ID with different content is rejected.
    /// Invalid operations leave both the state and accepted journal unchanged.
    pub fn apply(&mut self, event: JournalEvent) -> Result<ApplyOutcome> {
        if !valid_id(&event.event_id) {
            return Err(LedgerError::InvalidInput);
        }
        if let Some(index) = self.seen.get(&event.event_id) {
            return if self.journal[*index] == event {
                Ok(ApplyOutcome::Duplicate)
            } else {
                Err(LedgerError::EventIdConflict)
            };
        }

        let mut next = self.state.clone();
        next.transition(&self.config, &event.action, !self.journal.is_empty(), &ClosedHistory {
            durable: &self.closed_orders, staged: None,
        })?;
        let completed = next.take_closed_orders();
        self.state = next;
        self.closed_orders.extend(completed);
        self.seen.insert(event.event_id.clone(), self.journal.len());
        self.journal.push(event);
        Ok(ApplyOutcome::Applied)
    }

    /// Validate the whole new suffix without copying the existing event vector
    /// or ID index. The staged state is discarded if any event is invalid.
    pub(crate) fn prepare_append(&self, events: &[JournalEvent]) -> Result<PreparedAppend> {
        let mut next = self.state.clone();
        let mut ids = BTreeSet::new();
        let mut closed_orders = BTreeMap::new();
        for (index, event) in events.iter().enumerate() {
            if !valid_id(&event.event_id) {
                return Err(LedgerError::InvalidInput);
            }
            if self.seen.contains_key(&event.event_id) || !ids.insert(event.event_id.as_str()) {
                return Err(LedgerError::EventIdConflict);
            }
            next.transition(&self.config, &event.action, !self.journal.is_empty() || index > 0,
                &ClosedHistory { durable: &self.closed_orders, staged: Some(&closed_orders) })?;
            closed_orders.extend(next.take_closed_orders());
        }
        Ok(PreparedAppend {
            base_len: self.journal.len(),
            state: next,
            events: events.to_vec(),
            closed_orders,
        })
    }

    /// Used only by the exclusively owned writer after a confirmed database
    /// commit. No competing in-memory mutation can occur while staging.
    pub(crate) fn commit_append(&mut self, prepared: PreparedAppend) {
        assert_eq!(self.journal.len(), prepared.base_len, "Staged paper ledger changed");
        self.state = prepared.state;
        self.closed_orders.extend(prepared.closed_orders);
        for event in prepared.events {
            self.seen.insert(event.event_id.clone(), self.journal.len());
            self.journal.push(event);
        }
    }

    /// Restore only by reapplying accepted events to the original configuration.
    /// A duplicate in a stored journal is corruption, not a transport retry.
    pub fn replay(
        config: PaperConfig,
        events: impl IntoIterator<Item = JournalEvent>,
    ) -> Result<Self> {
        let mut ledger = Self::new(config)?;
        for event in events {
            if ledger.apply(event)? != ApplyOutcome::Applied {
                return Err(LedgerError::DuplicateReplayEvent);
            }
        }
        Ok(ledger)
    }
}

/// Consult both durable history and closed orders produced earlier in a staged
/// transaction without copying either map into the active economic state.
struct ClosedHistory<'a> {
    durable: &'a BTreeMap<String, PaperOrder>,
    staged: Option<&'a BTreeMap<String, PaperOrder>>,
}

impl ClosedHistory<'_> {
    fn get(&self, id: &str) -> Option<&PaperOrder> {
        self.durable.get(id).or_else(|| self.staged.and_then(|orders| orders.get(id)))
    }
}

impl State {
    fn take_closed_orders(&mut self) -> BTreeMap<String, PaperOrder> {
        let ids: Vec<_> = self.orders.iter().filter(|(_, order)| !order.is_open())
            .map(|(id, _)| id.clone()).collect();
        ids.into_iter().filter_map(|id| self.orders.remove(&id).map(|order| (id, order))).collect()
    }

    fn transition(&mut self, config: &PaperConfig, action: &Action, has_history: bool,
        closed: &ClosedHistory<'_>,
    ) -> Result<()> {
        match action {
            Action::Submit(terms) => {
                if self.risk.is_some() && terms.side == Side::Buy {
                    return Err(LedgerError::RiskObservationRequired);
                }
                self.submit(config, terms, closed)?;
            }
            Action::Fill {
                order_id,
                lots,
                price,
                fee,
            } => {
                if self.risk.is_some() && self.order_side(order_id, closed)? == Side::Buy {
                    return Err(LedgerError::RiskObservationRequired);
                }
                self.fill(config, order_id, *lots, *price, *fee, closed)?;
            }
            Action::Cancel { order_id } => self.cancel(order_id, closed)?,
            Action::HaltBuys => self.halt_buys(),
            Action::ConfigureRisk(policy) => {
                if has_history {
                    return Err(LedgerError::RiskAlreadyConfigured);
                }
                self.risk = Some(RiskTracker::new(*policy, config.initial_cash)?);
            }
            Action::ObserveRisk(observation) => {
                let evaluated = self.evaluate_risk(observation)?;
                if evaluated.breached() {
                    self.halt_buys();
                }
                self.risk = Some(evaluated);
            }
            Action::SealReplayBar { open_ms, sha256 } => {
                if *open_ms == 0 || sha256.len() != 64
                    || !sha256.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
                {
                    return Err(LedgerError::InvalidInput);
                }
                if self.risk.is_none() {
                    return Err(LedgerError::RiskNotConfigured);
                }
            }
            Action::GuardedSubmit { terms, observation } => {
                if terms.side != Side::Buy {
                    return Err(LedgerError::InvalidInput);
                }
                let before = self.require_buy_risk(observation)?;
                self.submit(config, terms, closed)?;
                self.finish_buy_risk(before, observation)?;
            }
            Action::GuardedFill { order_id, lots, price, fee, observation } => {
                if self.order_side(order_id, closed)? != Side::Buy {
                    return Err(LedgerError::InvalidInput);
                }
                let before = self.require_buy_risk(observation)?;
                self.fill(config, order_id, *lots, *price, *fee, closed)?;
                self.finish_buy_risk(before, observation)?;
            }
        }

        // Even an unexpected reservation inconsistency must fail closed.
        if self.reserved_cash()? > self.cash {
            return Err(LedgerError::InsufficientCash);
        }
        for asset in self.holdings.keys() {
            self.available_lots(asset)?;
        }
        Ok(())
    }

    fn snapshot(&self) -> Result<AccountSnapshot> {
        let reserved_cash = self.reserved_cash()?;
        let available_cash = self
            .cash
            .checked_sub(reserved_cash)
            .ok_or(LedgerError::InsufficientCash)?;
        Ok(AccountSnapshot {
            cash: self.cash,
            reserved_cash,
            available_cash,
            realized_pnl: self.realized_pnl,
            buys_halted: self.buys_halted,
            holdings: self.holdings.clone(),
            orders: self.orders.clone(),
            risk: self.risk.as_ref().map(RiskTracker::snapshot),
        })
    }


    fn order_side(&self, order_id: &str, closed: &ClosedHistory<'_>) -> Result<Side> {
        self.orders.get(order_id).or_else(|| closed.get(order_id))
            .map(|order| order.terms.side).ok_or(LedgerError::UnknownOrder)
    }

    fn evaluate_risk(&self, observation: &RiskObservation) -> Result<RiskTracker> {
        let tracker = self.risk.as_ref().ok_or(LedgerError::RiskNotConfigured)?;
        Ok(tracker.evaluate(&self.snapshot()?, observation)?)
    }

    fn require_buy_risk(&self, observation: &RiskObservation) -> Result<RiskTracker> {
        if self.buys_halted {
            return Err(LedgerError::BuysHalted);
        }
        let before = self.evaluate_risk(observation)?;
        if before.breached() {
            return Err(LedgerError::RiskLimit);
        }
        Ok(before)
    }

    fn finish_buy_risk(&mut self, before: RiskTracker, observation: &RiskObservation) -> Result<()> {
        let after = before.evaluate(&self.snapshot()?, observation)?;
        if after.breached() {
            return Err(LedgerError::RiskLimit);
        }
        self.risk = Some(after);
        Ok(())
    }

    fn reserved_cash(&self) -> Result<u64> {
        self.orders
            .values()
            .try_fold(0, |total, order| add(total, order.buy_reservation()?))
    }

    fn available_lots(&self, asset: &str) -> Result<u64> {
        let lots = self.holdings.get(asset).map_or(0, |holding| holding.lots);
        let reserved = self
            .orders
            .values()
            .filter(|order| {
                order.is_open() && order.terms.side == Side::Sell && order.terms.asset == asset
            })
            .try_fold(0, |total, order| add(total, order.remaining()))?;
        lots.checked_sub(reserved)
            .ok_or(LedgerError::InsufficientLots)
    }

    fn submit(&mut self, config: &PaperConfig, terms: &OrderTerms, closed: &ClosedHistory<'_>) -> Result<()> {
        if !valid_id(&terms.order_id)
            || !valid_asset(&terms.asset)
            || terms.asset == config.quote_asset
            || terms.lots == 0
            || terms.limit_price == 0
        {
            return Err(LedgerError::InvalidInput);
        }
        if self.orders.contains_key(&terms.order_id) || closed.get(&terms.order_id).is_some() {
            return Err(LedgerError::OrderIdConflict);
        }

        // Validate the notional for both sides, even if only buys reserve cash.
        let gross = mul(terms.lots, terms.limit_price)?;
        match terms.side {
            Side::Buy => {
                if self.buys_halted {
                    return Err(LedgerError::BuysHalted);
                }
                let required = add(gross, terms.max_fee)?;
                let available = self
                    .cash
                    .checked_sub(self.reserved_cash()?)
                    .ok_or(LedgerError::InsufficientCash)?;
                if required > available {
                    return Err(LedgerError::InsufficientCash);
                }
                if required > config.max_order_cost {
                    return Err(LedgerError::RiskLimit);
                }
                let basis = self
                    .holdings
                    .get(&terms.asset)
                    .map_or(0, |holding| holding.cost_basis);
                let exposure = self
                    .orders
                    .values()
                    .filter(|order| order.terms.asset == terms.asset)
                    .try_fold(basis, |total, order| add(total, order.buy_reservation()?))?;
                if add(exposure, required)? > config.max_asset_cost {
                    return Err(LedgerError::RiskLimit);
                }
                let mut assets: BTreeSet<&str> =
                    self.holdings.keys().map(String::as_str).collect();
                assets.extend(
                    self.orders
                        .values()
                        .filter(|order| order.is_open() && order.terms.side == Side::Buy)
                        .map(|order| order.terms.asset.as_str()),
                );
                assets.insert(terms.asset.as_str());
                if assets.len() > config.max_assets {
                    return Err(LedgerError::RiskLimit);
                }
            }
            Side::Sell => {
                if terms.lots > self.available_lots(&terms.asset)? {
                    return Err(LedgerError::InsufficientLots);
                }
            }
        }
        self.orders.insert(
            terms.order_id.clone(),
            PaperOrder {
                terms: terms.clone(),
                filled_lots: 0,
                paid_fee: 0,
                status: Status::Open,
            },
        );
        Ok(())
    }

    fn fill(
        &mut self,
        config: &PaperConfig,
        order_id: &str,
        lots: u64,
        price: u64,
        fee: u64,
        closed: &ClosedHistory<'_>,
    ) -> Result<()> {
        if lots == 0 || price == 0 {
            return Err(LedgerError::InvalidInput);
        }
        if closed.get(order_id).is_some() {
            return Err(LedgerError::ClosedOrder);
        }
        let mut order = self
            .orders
            .get(order_id)
            .cloned()
            .ok_or(LedgerError::UnknownOrder)?;
        if !order.is_open() {
            return Err(LedgerError::ClosedOrder);
        }
        if lots > order.remaining()
            || fee > order.terms.max_fee - order.paid_fee
            || (order.terms.side == Side::Buy && price > order.terms.limit_price)
            || (order.terms.side == Side::Sell && price < order.terms.limit_price)
        {
            return Err(LedgerError::FillOutsideTerms);
        }
        let gross = mul(lots, price)?;
        let asset = order.terms.asset.clone();
        match order.terms.side {
            Side::Buy => {
                if self.buys_halted {
                    return Err(LedgerError::BuysHalted);
                }
                let cost = add(gross, fee)?;
                self.cash = self
                    .cash
                    .checked_sub(cost)
                    .ok_or(LedgerError::InsufficientCash)?;
                let holding = self.holdings.entry(asset).or_default();
                holding.lots = add(holding.lots, lots)?;
                holding.cost_basis = add(holding.cost_basis, cost)?;
            }
            Side::Sell => {
                let proceeds = gross
                    .checked_sub(fee)
                    .ok_or(LedgerError::FillOutsideTerms)?;
                let holding = self
                    .holdings
                    .get_mut(&asset)
                    .ok_or(LedgerError::InsufficientLots)?;
                if lots > holding.lots {
                    return Err(LedgerError::InsufficientLots);
                }
                // u64 * u64 always fits u128, and allocation <= cost_basis.
                let basis = (u128::from(holding.cost_basis) * u128::from(lots)
                    / u128::from(holding.lots)) as u64;
                holding.lots -= lots;
                holding.cost_basis -= basis;
                if holding.lots == 0 {
                    self.holdings.remove(&asset);
                }
                self.cash = add(self.cash, proceeds)?;
                self.realized_pnl = self
                    .realized_pnl
                    .checked_add(i128::from(proceeds) - i128::from(basis))
                    .ok_or(LedgerError::ArithmeticOverflow)?;
            }
        }

        order.filled_lots = add(order.filled_lots, lots)?;
        order.paid_fee = add(order.paid_fee, fee)?;
        order.status = if order.remaining() == 0 {
            Status::Filled
        } else {
            Status::PartiallyFilled
        };
        self.orders.insert(order_id.to_owned(), order);
        if self.realized_pnl <= -i128::from(config.max_realized_loss) {
            self.halt_buys();
        }
        Ok(())
    }

    fn cancel(&mut self, order_id: &str, closed: &ClosedHistory<'_>) -> Result<()> {
        if closed.get(order_id).is_some() {
            return Err(LedgerError::ClosedOrder);
        }
        let order = self
            .orders
            .get_mut(order_id)
            .ok_or(LedgerError::UnknownOrder)?;
        if !order.is_open() {
            return Err(LedgerError::ClosedOrder);
        }
        order.status = Status::Canceled;
        Ok(())
    }

    fn halt_buys(&mut self) {
        self.buys_halted = true;
        for order in self.orders.values_mut() {
            if order.is_open() && order.terms.side == Side::Buy {
                order.status = Status::Canceled;
            }
        }
    }
}
