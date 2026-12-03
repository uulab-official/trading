"""Read-only bridge from audited closed candles to a spot order risk review.

No broker connection, order submission, automatic approval or portfolio mutation.
All risk inputs are operator-supplied and remain unauthenticated.
"""

import argparse
import sys
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "packages/data", ROOT / "packages/strategy"):
    sys.path.insert(0, str(directory))

from trading_data.candle import Candle, CandleBuffer
from trading_strategy.base import StrategyConfig
from trading_strategy.ma_strategy import MACrossStrategy

from tools import binance_public_archive as archive
from tools import binance_testnet_readonly as broker

POLICY_FIELDS = {
    "version",
    "base",
    "interval",
    "strategy_id",
    "fast",
    "slow",
    "max_order_notional",
    "max_total_exposure_bps",
    "max_asset_exposure_bps",
    "max_daily_loss_bps",
    "max_drawdown_bps",
    "fee_buffer_bps",
    "max_age_ms",
    "max_price_deviation_bps",
}
STATE_FIELDS = {
    "version",
    "mode",
    "account_ref",
    "as_of_ms",
    "utc_day",
    "day_start_equity",
    "peak_equity",
    "balances",
    "marks",
    "unresolved_orders",
    "operator_stop",
}


def require(condition, reason):
    broker.require(condition, reason)


def decimal_amount(value, *, positive=False):
    normalized = broker.amount(value, positive=positive)
    require(normalized == value, "noncanonical_amount")
    return Fraction(value)


def policy_check(policy):
    require(isinstance(policy, dict) and set(policy) == POLICY_FIELDS, "invalid_risk_policy")
    require(type(policy["version"]) is int and policy["version"] == 1, "invalid_version")
    base = broker.asset(policy["base"])
    require(base != "USDT" and 2 <= len(base) <= 20, "invalid_base")
    require(policy["interval"] in archive.INTERVALS, "invalid_interval")
    strategy_id = policy["strategy_id"]
    require(
        isinstance(strategy_id, str)
        and 1 <= len(strategy_id) <= 32
        and strategy_id.isascii()
        and strategy_id.replace("-", "").replace("_", "").isalnum(),
        "invalid_strategy_id",
    )
    fast = broker.integer(policy["fast"], 1, 238)
    broker.integer(policy["slow"], fast + 1, 239)
    decimal_amount(policy["max_order_notional"], positive=True)
    total = broker.integer(policy["max_total_exposure_bps"], 1, 10_000)
    broker.integer(policy["max_asset_exposure_bps"], 1, total)
    for key in ("max_daily_loss_bps", "max_drawdown_bps"):
        broker.integer(policy[key], 1, 9999)
    broker.integer(policy["fee_buffer_bps"], 1, 1000)
    broker.integer(policy["max_age_ms"], 1000, 180_000)
    broker.integer(policy["max_price_deviation_bps"], 1, 1000)
    return policy


def utc_day(now):
    return datetime.fromtimestamp(now / 1000, timezone.utc).date().isoformat()


def state_check(state, policy, now):
    require(isinstance(state, dict) and set(state) == STATE_FIELDS, "invalid_risk_snapshot")
    require(
        type(state["version"]) is int
        and state["version"] == 1
        and state["mode"] == "operator_supplied_spot_risk_snapshot",
        "invalid_snapshot_mode",
    )
    broker.digest(state["account_ref"])
    observed = broker.integer(state["as_of_ms"], 1)
    require(0 <= now - observed <= policy["max_age_ms"], "stale_or_future_account")
    require(
        state["utc_day"] == utc_day(now) == utc_day(observed),
        "daily_baseline_not_current",
    )
    decimal_amount(state["day_start_equity"], positive=True)
    decimal_amount(state["peak_equity"], positive=True)
    broker.integer(state["unresolved_orders"], 0, 100_000)
    broker.boolean(state["operator_stop"])
    require(
        broker.normalize_balances(state["balances"]) == state["balances"],
        "noncanonical_balance_rows",
    )
    marks = broker.object_list(state["marks"], broker.MAX_BALANCES)
    assets = {row["asset"] for row in state["balances"] if row["asset"] != "USDT"}
    assets.add(policy["base"])
    prices = {}
    for row in marks:
        require(set(row) == {"asset", "price", "observed_ms"}, "invalid_mark_schema")
        asset = broker.asset(row["asset"])
        require(asset != "USDT" and asset not in prices, "duplicate_or_quote_mark")
        stamp = broker.integer(row["observed_ms"], 1)
        require(
            0 <= now - stamp <= policy["max_age_ms"] and stamp <= observed,
            "stale_or_future_mark",
        )
        prices[asset] = decimal_amount(row["price"], positive=True)
    require(set(prices) == assets, "missing_or_extra_asset_mark")
    return prices


def signal_from_window(window, policy, now):
    """Reuse the existing MA crossover; seed its prior state before the last bar."""
    policy_check(policy)
    identity = window["identity"]
    require(
        identity["symbol"] == policy["base"] + "USDT"
        and identity["interval"] == policy["interval"],
        "market_identity_mismatch",
    )
    broker.digest(window["archive_head_sha256"])
    bars = window["bars"]
    require(len(bars) == policy["slow"] + 1, "wrong_signal_window_length")
    step = archive.INTERVALS[policy["interval"]]
    buffer = CandleBuffer(max_size=500, timeframe=policy["interval"])
    strategy = MACrossStrategy(
        StrategyConfig(
            name=policy["strategy_id"],
            symbol=policy["base"] + "/USDT",
            timeframe=policy["interval"],
        ),
        fast_period=policy["fast"],
        slow_period=policy["slow"],
    )
    start = broker.integer(bars[0]["open_ms"], 1)
    signal = None
    for index, row in enumerate(bars):
        stamp = start + index * step
        require(row["open_ms"] == stamp, "noncontiguous_signal_window")
        validated = archive.validated_bar(
            (
                stamp,
                stamp + step - 1,
                row["open"],
                row["high"],
                row["low"],
                row["close"],
                row["volume"],
            ),
            step,
        )
        buffer.add_candle(Candle(validated[0], *validated[2:]))
        if index >= policy["slow"] - 1:
            # Ignore initial warmup signal; only evaluate the actual crossover.
            signal = strategy.analyze(buffer)
    closed = bars[-1]["open_ms"] + step - 1
    require(0 <= now - closed <= policy["max_age_ms"], "stale_or_future_closed_bar")
    require(signal is not None, "missing_strategy_result")
    return {
        "strategy_id": policy["strategy_id"],
        "symbol": identity["symbol"],
        "interval": identity["interval"],
        "last_open_ms": bars[-1]["open_ms"],
        "last_close_ms": closed,
        "close": bars[-1]["close"],
        "side": signal.type.value.upper(),
        "archive_head_sha256": window["archive_head_sha256"],
    }


def bps(numerator, denominator):
    require(denominator > 0, "nonpositive_equity")
    return int(numerator * 10_000 / denominator)


def review(window, policy, state, *, side, quantity, limit_price, now):
    """Evaluate explicitly supplied order terms, never create or send an order."""
    policy_check(policy)
    now = broker.integer(now, 1)
    prices = state_check(state, policy, now)
    signal = signal_from_window(window, policy, now)
    require(side in ("BUY", "SELL"), "invalid_side")
    qty = decimal_amount(quantity, positive=True)
    limit = decimal_amount(limit_price, positive=True)
    base = policy["base"]
    free = {row["asset"]: Fraction(row["free"]) for row in state["balances"]}
    locked = {row["asset"]: Fraction(row["locked"]) for row in state["balances"]}
    holdings = {asset: free[asset] + locked[asset] for asset in free}
    marked = {asset: holdings.get(asset, Fraction(0)) * price for asset, price in prices.items()}
    exposure = sum(marked.values(), Fraction(0))
    equity = holdings.get("USDT", Fraction(0)) + exposure
    require(equity > 0, "nonpositive_equity")
    day = Fraction(state["day_start_equity"])
    peak = max(Fraction(state["peak_equity"]), equity)
    daily_loss = max(day - equity, Fraction(0))
    drawdown = peak - equity
    gross = qty * limit
    fee = gross * policy["fee_buffer_bps"] / 10_000
    mark = prices[base]
    buy = side == "BUY"
    adverse = max(limit - mark if buy else mark - limit, Fraction(0)) * qty
    projected_equity = equity - fee - adverse
    asset_exposure = marked[base]
    change = qty * (max(mark, limit) if buy else mark)
    next_asset = asset_exposure + change if buy else asset_exposure - change
    next_total = exposure + change if buy else exposure - change
    reasons = []
    if signal["side"] != side:
        reasons.append("no_matching_crossover")
    close = Fraction(signal["close"])
    deviation = policy["max_price_deviation_bps"]
    if abs(mark - close) * 10_000 > close * deviation:
        reasons.append("mark_deviation_from_closed_bar")
    if abs(limit - mark) * 10_000 > mark * deviation:
        reasons.append("limit_deviation_from_mark")
    if state["operator_stop"]:
        reasons.append("operator_stop")
    if state["unresolved_orders"]:
        reasons.append("unresolved_order")
    if any(locked.values()):
        reasons.append("locked_asset_balance")
    if gross + fee > Fraction(policy["max_order_notional"]):
        reasons.append("order_budget_exceeded")
    if daily_loss * 10_000 >= day * policy["max_daily_loss_bps"]:
        reasons.append("daily_loss_limit")
    if drawdown * 10_000 >= peak * policy["max_drawdown_bps"]:
        reasons.append("drawdown_limit")
    if buy and free.get("USDT", 0) < gross + fee:
        reasons.append("insufficient_quote_with_fee_buffer")
    if not buy and free.get(base, 0) < qty:
        reasons.append("insufficient_base")
    projected_total_bps = None
    projected_asset_bps = None
    if projected_equity <= 0 or next_total < 0 or next_asset < 0:
        reasons.append("invalid_projected_portfolio")
    else:
        projected_total_bps = bps(next_total, projected_equity)
        projected_asset_bps = bps(next_asset, projected_equity)
        if next_total * 10_000 > projected_equity * policy["max_total_exposure_bps"]:
            reasons.append("total_exposure_limit")
        if next_asset * 10_000 > projected_equity * policy["max_asset_exposure_bps"]:
            reasons.append("asset_exposure_limit")
        if max(day - projected_equity, 0) * 10_000 >= day * policy["max_daily_loss_bps"]:
            reasons.append("projected_daily_loss_limit")
        if max(peak - projected_equity, 0) * 10_000 >= peak * policy["max_drawdown_bps"]:
            reasons.append("projected_drawdown_limit")
    # Same account, strategy configuration and closed bar map to one review ID,
    # irrespective of the chosen order price, risk snapshot or process restart.
    identity = archive.digest(
        "spot-signal-review-v1",
        state["account_ref"],
        {
            "base": base,
            "interval": policy["interval"],
            "strategy_id": policy["strategy_id"],
            "fast": policy["fast"],
            "slow": policy["slow"],
            "last_open_ms": signal["last_open_ms"],
        },
    )
    return {
        "version": 1,
        "mode": "offline_spot_signal_risk_review",
        "decision": "blocked" if reasons else "manual_review_candidate",
        "reasons": reasons,
        "review_id": identity,
        "as_of_ms": now,
        "account_ref": state["account_ref"],
        "signal": signal,
        "order_preview": {"side": side, "quantity": quantity, "limit_price": limit_price},
        "risk": {
            "daily_loss_bps": bps(daily_loss, day),
            "drawdown_bps": bps(drawdown, peak),
            "current_exposure_bps": bps(exposure, equity),
            "projected_total_exposure_bps": projected_total_bps,
            "projected_asset_exposure_bps": projected_asset_bps,
            "fee_buffer_bps": policy["fee_buffer_bps"],
            "mark_deviation_bps": bps(abs(mark - close), close),
            "limit_deviation_bps": bps(abs(limit - mark), mark),
        },
        "risk_snapshot_authenticated": False,
        "funding_flows_verified": False,
        "actual_execution_costs_verified": False,
        "market_price_executable": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "automatic_strategy_promotion": False,
    }


def read_pinned(path, digest):
    raw = broker.read_evidence_bytes(path, broker.digest(digest))
    value = broker.decode(raw)
    require(isinstance(value, dict), "invalid_input_object")
    return value


def capture_window(path, expected, policy, *, clock=archive.now_ms):
    policy_check(policy)
    broker.digest(expected)
    first = archive.status(
        path, expected_head=expected, clock=clock, max_age_ms=policy["max_age_ms"]
    )
    require(first["capture_current"], "archive_not_current")
    window = archive.export_window(path, policy["slow"] + 1)
    require(
        window["archive_head_sha256"] == expected
        and window["bars"][-1]["open_ms"] == first["last_open_ms"],
        "archive_changed",
    )
    last = archive.status(
        path, expected_head=expected, clock=clock, max_age_ms=policy["max_age_ms"]
    )
    require(last["capture_current"], "archive_not_current")
    return window


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("archive", "policy", "risk-snapshot", "output-dir"):
        parser.add_argument("--" + field, type=Path, required=True)
    for field in (
        "expected-archive-head",
        "expected-policy-sha256",
        "expected-risk-sha256",
        "side",
        "quantity",
        "limit-price",
    ):
        parser.add_argument("--" + field, required=True)
    args = parser.parse_args(argv)
    try:
        policy = policy_check(read_pinned(args.policy, args.expected_policy_sha256))
        state = read_pinned(args.risk_snapshot, args.expected_risk_sha256)
        window = capture_window(args.archive, args.expected_archive_head, policy)
        result = review(
            window,
            policy,
            state,
            side=args.side,
            quantity=args.quantity,
            limit_price=args.limit_price,
            now=archive.now_ms(),
        )
        result["policy_sha256"] = args.expected_policy_sha256
        result["risk_snapshot_sha256"] = args.expected_risk_sha256
        require(
            args.output_dir.is_dir() and not args.output_dir.is_symlink(), "unsafe_review_directory"
        )
        target = args.output_dir / (result["review_id"] + ".json")
        broker.publish(target, result)
        print(broker.canonical(result).decode("ascii"))
        return 3 if result["decision"] == "blocked" else 0
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        ArithmeticError,
        RuntimeError,
    ):
        print("Signal risk review refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
