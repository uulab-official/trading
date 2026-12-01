//! Closed-bar price-channel hypothesis for offline paper replay only.
use std::collections::VecDeque;
use crate::core::models::Candle;
use crate::strategy::{Signal, Strategy};
use serde_json::json;

pub(crate) struct DonchianStrategy {
    name: String,
    entry_period: usize,
    exit_period: usize,
    previous: VecDeque<(f64, f64)>,
}

impl DonchianStrategy {
    /// Periods are validated by the bounded replay configuration.
    pub(crate) fn new(name: String, entry_period: usize, exit_period: usize) -> Self {
        Self {
            name, entry_period, exit_period,
            previous: VecDeque::with_capacity(entry_period),
        }
    }
}

impl Strategy for DonchianStrategy {
    fn name(&self) -> &str { &self.name }

    fn on_candle(&mut self, candle: &Candle) -> Signal {
        // Use only completed candles strictly before the signal candle.
        // Repeated breakouts are intentional: the replay ledger enforces
        // one long position, pending intent and risk gates independently.
        let signal = if self.previous.len() == self.entry_period {
            let upper = self.previous.iter().map(|(high, _)| *high).fold(f64::NEG_INFINITY, f64::max);
            let lower = self.previous.iter().rev().take(self.exit_period)
                .map(|(_, low)| *low).fold(f64::INFINITY, f64::min);
            if candle.close > upper { Signal::Buy }
            else if candle.close < lower { Signal::Sell }
            else { Signal::Hold }
        } else { Signal::Hold };
        if self.previous.len() == self.entry_period { self.previous.pop_front(); }
        self.previous.push_back((candle.high, candle.low));
        signal
    }

    fn get_parameters(&self) -> serde_json::Value {
        json!({"entry_period": self.entry_period, "exit_period": self.exit_period})
    }
}
