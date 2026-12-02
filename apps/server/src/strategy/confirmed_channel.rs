//! A fixed, research-only price-channel confirmation hypothesis.
//! Inputs in the paper engine are validated integral price/volume units.
use std::collections::VecDeque;
use crate::core::models::Candle;
use crate::strategy::{Signal, Strategy};
use serde_json::json;

pub(crate) struct ConfirmedChannelStrategy {
    name: String,
    entry_period: usize,
    exit_period: usize,
    min_volume_ratio_bps: u16,
    max_signal_range_bps: u16,
    previous: VecDeque<(u64, u64, u64)>,
}

fn integer(value: f64) -> Option<u64> {
    if value.is_finite() && value >= 0.0 && value <= ((1u64 << 53) - 1) as f64
        && value.fract() == 0.0 {
        Some(value as u64)
    } else { None }
}

impl ConfirmedChannelStrategy {
    pub(crate) fn new(
        name: String, entry_period: usize, exit_period: usize,
        min_volume_ratio_bps: u16, max_signal_range_bps: u16,
    ) -> Self {
        Self {
            name, entry_period, exit_period, min_volume_ratio_bps, max_signal_range_bps,
            previous: VecDeque::with_capacity(entry_period),
        }
    }
}

impl Strategy for ConfirmedChannelStrategy {
    fn name(&self) -> &str { &self.name }

    fn on_candle(&mut self, candle: &Candle) -> Signal {
        let (Some(high), Some(low), Some(close), Some(volume)) =
            (integer(candle.high), integer(candle.low), integer(candle.close), integer(candle.volume))
        else {
            self.previous.clear();
            return Signal::Hold;
        };
        if low == 0 || low > close || close > high {
            self.previous.clear();
            return Signal::Hold;
        }
        let signal = if self.previous.len() == self.entry_period {
            let upper = self.previous.iter().map(|(h, _, _)| *h).max().unwrap_or(0);
            let lower = self.previous.iter().rev().take(self.exit_period)
                .map(|(_, l, _)| *l).min().unwrap_or(0);
            // The exit is never blocked by the entry-only filters.
            if close < lower {
                Signal::Sell
            } else {
                let prior_volume: u128 = self.previous.iter().map(|(_, _, v)| u128::from(*v)).sum();
                let confirmed_volume = prior_volume > 0 && volume > 0
                    && u128::from(volume) * self.entry_period as u128 * 10_000
                        >= prior_volume * u128::from(self.min_volume_ratio_bps);
                let bounded_range = u128::from(high - low) * 10_000
                    <= u128::from(close) * u128::from(self.max_signal_range_bps);
                if close > upper && confirmed_volume && bounded_range {
                    Signal::Buy
                } else {
                    Signal::Hold
                }
            }
        } else {
            Signal::Hold
        };
        // Current closed candle is inserted only after comparison; no future
        // or current candle is included in the preceding channel/volume mean.
        if self.previous.len() == self.entry_period { self.previous.pop_front(); }
        self.previous.push_back((high, low, volume));
        signal
    }

    fn get_parameters(&self) -> serde_json::Value {
        json!({
            "entry_period": self.entry_period,
            "exit_period": self.exit_period,
            "min_volume_ratio_bps": self.min_volume_ratio_bps,
            "max_signal_range_bps": self.max_signal_range_bps,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{DateTime, Utc};

    fn candle(high: u64, low: u64, close: u64, volume: u64) -> Candle {
        Candle {
            symbol: "DEMOUSDT".into(), timeframe: "1m".into(),
            timestamp: DateTime::<Utc>::from_timestamp_millis(60_000).unwrap(),
            open: close as f64, high: high as f64, low: low as f64,
            close: close as f64, volume: volume as f64,
        }
    }

    fn warmed() -> ConfirmedChannelStrategy {
        let mut strategy = ConfirmedChannelStrategy::new("test".into(), 2, 2, 12_000, 200);
        for _ in 0..2 {
            assert_eq!(strategy.on_candle(&candle(100, 100, 100, 10)), Signal::Hold);
        }
        strategy
    }

    #[test]
    fn requires_strict_breakout_volume_confirmation_and_range_limit() {
        assert_eq!(warmed().on_candle(&candle(101, 101, 101, 12)), Signal::Buy);
        assert_eq!(warmed().on_candle(&candle(101, 101, 101, 11)), Signal::Hold);
        assert_eq!(warmed().on_candle(&candle(101, 98, 101, 12)), Signal::Hold);
        assert_eq!(warmed().on_candle(&candle(100, 100, 100, 100)), Signal::Hold);
    }

    #[test]
    fn exits_do_not_depend_on_volume_or_range_filters() {
        assert_eq!(warmed().on_candle(&candle(110, 90, 90, 0)), Signal::Sell);
    }

    #[test]
    fn zero_prior_volume_and_invalid_integer_input_fail_closed() {
        let mut strategy = ConfirmedChannelStrategy::new("test".into(), 2, 2, 12_000, 200);
        for _ in 0..2 {
            assert_eq!(strategy.on_candle(&candle(100, 100, 100, 0)), Signal::Hold);
        }
        assert_eq!(strategy.on_candle(&candle(101, 101, 101, 100)), Signal::Hold);
        let mut invalid = candle(102, 102, 102, 100);
        invalid.volume = 0.5;
        assert_eq!(strategy.on_candle(&invalid), Signal::Hold);
        assert_eq!(strategy.on_candle(&candle(103, 103, 103, 100)), Signal::Hold);
    }
}
