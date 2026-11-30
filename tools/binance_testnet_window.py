"""Explicit Spot Testnet bounded multi-symbol read-only account evidence.

The output is a scoped comparison, never an instruction to trade.
No production API, submission, cancellation or transfer route is available.
"""

import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker

MODE = "testnet_windowed_account_evidence"
MAX_SYMBOLS = 4
MAX_ROWS = 8000
MAX_PAGES = 24  # total trade-page requests per round
PAGE_LIMIT = broker.MAX_WINDOW_TRADES
SCALE = 18
UNIT = 10**SCALE
WINDOW_GRACE_MS = 5000


def require(condition, reason):
    broker.require(condition, reason)


def scope_pairs(pairs):
    require(isinstance(pairs, list) and 1 <= len(pairs) <= MAX_SYMBOLS, "invalid_pair_count")
    result = []
    for pair in pairs:
        require(
            isinstance(pair, dict) and set(pair) == {"base", "quote", "symbol"},
            "invalid_pair_shape",
        )
        base = broker.asset(pair["base"])
        quote = broker.asset(pair["quote"])
        symbol = broker.symbol(pair["symbol"])
        require(base != quote and base + quote == symbol, "invalid_pair_identity")
        result.append({"base": base, "quote": quote, "symbol": symbol})
    result = broker.unique_sorted(result, "symbol")
    return result


def parse_pair(text):
    parts = text.split("/")
    require(len(parts) == 2, "pair_requires_base_and_quote")
    return {"base": parts[0], "quote": parts[1], "symbol": "".join(parts)}


def all_orders(raw, observed_ms):
    groups = {}
    for row in broker.object_list(raw, broker.MAX_ORDERS):
        symbol = broker.symbol(row["symbol"])
        groups.setdefault(symbol, []).append(row)
    result = []
    for symbol in sorted(groups):
        result.extend(
            {"symbol": symbol, **row}
            for row in broker.normalize_orders(groups[symbol], symbol, observed_ms)
        )
    return result


def canonical_orders(rows, observed_ms):
    raw = []
    for row in broker.object_list(rows, broker.MAX_ORDERS):
        raw.append(
            {
                "symbol": row["symbol"],
                "orderId": row["order_id"],
                "side": row["side"],
                "type": row["type"],
                "status": row["status"],
                "price": row["price"],
                "origQty": row["original_qty"],
                "executedQty": row["filled_qty"],
                "cummulativeQuoteQty": row["cumulative_quote_qty"],
                "stopPrice": row["stop_price"],
                "icebergQty": row["iceberg_qty"],
                "time": row["created_ms"],
                "updateTime": row["updated_ms"],
            }
        )
    return all_orders(raw, observed_ms)


def canonical_trades(rows, pairs, start, end, observed_ms):
    groups = {pair["symbol"]: [] for pair in pairs}
    for row in broker.object_list(rows, MAX_ROWS):
        require(row["symbol"] in groups, "unscoped_trade")
        groups[row["symbol"]].append(
            {
                "symbol": row["symbol"],
                "id": row["trade_id"],
                "orderId": row["order_id"],
                "price": row["price"],
                "qty": row["qty"],
                "quoteQty": row["quote_qty"],
                "commission": row["fee"],
                "commissionAsset": row["fee_asset"],
                "time": row["time_ms"],
                "isBuyer": row["buyer"],
                "isMaker": row["maker"],
            }
        )
    result = []
    for symbol in sorted(groups):
        for row in broker.normalize_trades(groups[symbol], symbol, observed_ms, MAX_ROWS):
            require(start <= row["time_ms"] <= end, "trade_outside_requested_window")
            result.append({"symbol": symbol, **row})
    return result


def trade_window(reader, pairs, start, end, capture_started):
    """Bisect saturated inclusive time windows; never assume a full page is final.

    Even a short complete response is only evidence of the broker's returned
    records, not proof of its historical retention or all account movements.
    """
    pages = 0
    result = []
    for pair in pairs:
        symbol = pair["symbol"]
        stack = [(start, end)]
        while stack:
            require(
                pages < MAX_PAGES and len(result) <= MAX_ROWS,
                "trade_window_page_budget_exhausted",
            )
            require(
                0 <= reader.clock() - capture_started <= broker.MAX_CAPTURE_MS,
                "capture_time_budget",
            )
            lo, hi = stack.pop()
            raw = reader.get("myTrades", symbol, PAGE_LIMIT, start_ms=lo, end_ms=hi)
            pages += 1
            rows = broker.normalize_trades(raw, symbol, reader.clock(), PAGE_LIMIT)
            require(
                all(lo <= row["time_ms"] <= hi for row in rows),
                "trade_outside_requested_window",
            )
            if len(rows) == PAGE_LIMIT:
                require(lo < hi, "saturated_single_millisecond")
                middle = (lo + hi) // 2
                stack.extend(((middle + 1, hi), (lo, middle)))
                continue
            result.extend({"symbol": symbol, **row} for row in rows)
            require(len(result) <= MAX_ROWS, "trade_row_budget_exhausted")
    keys = [(row["symbol"], row["trade_id"]) for row in result]
    require(len(keys) == len(set(keys)), "duplicate_trade_identity_across_pages")
    return sorted(result, key=lambda row: (row["symbol"], row["trade_id"]))


def one_round(reader, pairs, start, end, capture_started):
    account = broker.normalize_account(reader.get("account"), reader.secret, reader.clock())
    orders = all_orders(reader.get("openOrders", all_symbols=True), reader.clock())
    trades = trade_window(reader, pairs, start, end, capture_started)
    return {**account, "open_orders": orders, "trades": trades}


def capture(reader, pairs, start, end):
    pairs = scope_pairs(pairs)
    start = broker.integer(start, 1)
    end = broker.integer(end, start)
    require(end - start < broker.MAX_WINDOW_MS, "trade_window_too_large")
    began = reader.check_clock()
    require(end + WINDOW_GRACE_MS <= began, "trade_window_not_closed")
    first = one_round(reader, pairs, start, end, began)
    second = one_round(reader, pairs, start, end, began)
    finished = reader.check_clock()
    require(0 <= finished - began <= broker.MAX_CAPTURE_MS, "capture_time_budget")
    require(first == second, "observations_changed_during_capture")
    return validate(
        {
            "version": 1,
            "mode": MODE,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "key_permissions_verified": False,
            "history_complete": False,
            "atomic_broker_snapshot": False,
            "observation": "two_equal_bounded_window_reads",
            "pairs": pairs,
            "window_start_ms": start,
            "window_end_ms": end,
            "started_ms": began,
            "finished_ms": finished,
            **second,
        }
    )


def validate(data):
    fields = {
        "version",
        "mode",
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
        "observation",
        "pairs",
        "window_start_ms",
        "window_end_ms",
        "started_ms",
        "finished_ms",
        "account_ref",
        "account_update_ms",
        "account_flags",
        "balances",
        "open_orders",
        "trades",
    }
    require(isinstance(data, dict) and set(data) == fields, "invalid_window_evidence_schema")
    require(type(data["version"]) is int and data["version"] == 1, "invalid_evidence_version")
    require(data["mode"] == MODE, "wrong_evidence_mode")
    for flag in (
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
    ):
        require(data[flag] is False, "invalid_evidence_flag")
    require(data["observation"] == "two_equal_bounded_window_reads", "invalid_observation")
    pairs = scope_pairs(data["pairs"])
    require(pairs == data["pairs"], "noncanonical_pair_scope")
    began = broker.integer(data["started_ms"], 1)
    finished = broker.integer(data["finished_ms"], began, began + broker.MAX_CAPTURE_MS)
    start = broker.integer(data["window_start_ms"], 1)
    end = broker.integer(data["window_end_ms"], start)
    require(
        end - start < broker.MAX_WINDOW_MS and end + WINDOW_GRACE_MS <= began,
        "invalid_trade_window",
    )
    broker.digest(data["account_ref"])
    broker.timestamp(data["account_update_ms"], finished, allow_zero=True)
    flags = data["account_flags"]
    require(
        isinstance(flags, dict) and set(flags) == {"canTrade", "canWithdraw", "canDeposit"},
        "invalid_account_flags",
    )
    for value in flags.values():
        broker.boolean(value)
    require(broker.normalize_balances(data["balances"]) == data["balances"], "bad_balances")
    require(canonical_orders(data["open_orders"], finished) == data["open_orders"], "bad_orders")
    require(
        canonical_trades(data["trades"], pairs, start, end, finished) == data["trades"],
        "bad_trades",
    )
    return data


def atoms(text):
    whole, _, fraction = broker.amount(text).partition(".")
    return int(whole) * UNIT + int(fraction.ljust(SCALE, "0"))


def decimal_atoms(value):
    sign = "-" if value < 0 else ""
    whole, remainder = divmod(abs(value), UNIT)
    fraction = f"{remainder:018d}".rstrip("0")
    return f"{sign}{whole}" + (f".{fraction}" if fraction else "")


def flows(evidence):
    """Exact net base/quote/commission movement from returned scoped trades only."""
    pairs = {pair["symbol"]: pair for pair in evidence["pairs"]}
    totals = {}
    for row in evidence["trades"]:
        pair = pairs[row["symbol"]]
        side = 1 if row["buyer"] else -1
        base, quote, fee_asset = pair["base"], pair["quote"], row["fee_asset"]
        for asset, change in (
            (base, side * atoms(row["qty"])),
            (quote, -side * atoms(row["quote_qty"])),
            (fee_asset, -atoms(row["fee"])),
        ):
            totals[asset] = totals.get(asset, 0) + change
    return {asset: decimal_atoms(value) for asset, value in sorted(totals.items()) if value}


def order_trade_checks(evidence):
    symbols = {pair["symbol"] for pair in evidence["pairs"]}
    grouped = {}
    for trade in evidence["trades"]:
        key = (trade["symbol"], trade["order_id"])
        grouped.setdefault(key, []).append(trade)
    result = {"matched": 0, "mismatched": 0, "outside_window": 0, "unscoped": 0}
    for order in evidence["open_orders"]:
        if order["symbol"] not in symbols:
            result["unscoped"] += 1
            continue
        if not (
            evidence["window_start_ms"] <= order["created_ms"]
            and order["updated_ms"] <= evidence["window_end_ms"]
        ):
            result["outside_window"] += 1
            continue
        trades = grouped.get((order["symbol"], order["order_id"]), [])
        matches = (
            sum(atoms(row["qty"]) for row in trades) == atoms(order["filled_qty"])
            and sum(atoms(row["quote_qty"]) for row in trades)
            == atoms(order["cumulative_quote_qty"])
            and all(
                row["buyer"] == (order["side"] == "BUY")
                and order["created_ms"] <= row["time_ms"] <= order["updated_ms"]
                for row in trades
            )
        )
        result["matched" if matches else "mismatched"] += 1
    return result


def composite_diff(left, right, fields):
    left = {tuple(row[field] for field in fields): row for row in left}
    right = {tuple(row[field] for field in fields): row for row in right}
    return {
        "missing": len(left.keys() - right.keys()),
        "unexpected": len(right.keys() - left.keys()),
        "changed": sum(left[key] != right[key] for key in left.keys() & right.keys()),
    }


def compare(expected, observed, *, clock=broker.now_ms, max_age_ms=120_000):
    expected = validate(expected)
    observed = validate(observed)
    require(
        all(
            expected[key] == observed[key]
            for key in ("account_ref", "pairs", "window_start_ms", "window_end_ms")
        ),
        "account_or_scope_mismatch",
    )
    require(expected["finished_ms"] <= observed["started_ms"], "overlapping_observations")
    require(
        expected["account_update_ms"] <= observed["account_update_ms"], "account_time_regressed"
    )
    age = broker.integer(clock(), 1) - observed["finished_ms"]
    require(0 <= age <= broker.integer(max_age_ms, 1000, 600_000), "stale_observation")
    differences = {
        "balances": composite_diff(expected["balances"], observed["balances"], ("asset",)),
        "open_orders": composite_diff(
            expected["open_orders"], observed["open_orders"], ("symbol", "order_id")
        ),
        "trades": composite_diff(expected["trades"], observed["trades"], ("symbol", "trade_id")),
    }
    checks = order_trade_checks(observed)
    changed_flags = expected["account_flags"] != observed["account_flags"]
    matching = not changed_flags and not any(any(row.values()) for row in differences.values())
    return {
        "version": 1,
        "mode": "offline_testnet_window_comparison",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "authentication_reverified": False,
        "full_ledger_reconciled": False,
        "history_complete": False,
        "scoped_evidence_matches": matching,
        "covered_open_order_checks_pass": checks["mismatched"] == 0,
        "all_open_orders_covered": checks["outside_window"] == 0 and checks["unscoped"] == 0,
        "account_flags_changed": changed_flags,
        "differences": differences,
        "open_order_trade_checks": checks,
        "scoped_trade_net_flows": flows(observed),
        "observed_age_ms": age,
    }


def read_evidence(path, expected_sha256):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), "unsafe_evidence_file")
    with path.open("rb") as handle:
        raw = handle.read(broker.MAX_FILE + 1)
    require(len(raw) <= broker.MAX_FILE, "oversized_evidence")
    require(
        hashlib.sha256(raw).hexdigest() == broker.digest(expected_sha256),
        "evidence_digest_mismatch",
    )
    evidence = validate(broker.decode(raw))
    require(broker.canonical(evidence) == raw, "noncanonical_evidence")
    return evidence


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    get = sub.add_parser("capture")
    get.add_argument("--allow-testnet-readonly", action="store_true", required=True)
    get.add_argument("--pair", action="append", required=True, help="Explicit BASE/QUOTE")
    get.add_argument("--start-ms", type=int, required=True)
    get.add_argument("--end-ms", type=int, required=True)
    get.add_argument("--output", type=Path, required=True)
    review = sub.add_parser("compare")
    for field in ("expected", "observed"):
        review.add_argument(f"--{field}", required=True, type=Path)
        review.add_argument(f"--{field}-sha256", required=True)
    review.add_argument("--max-age-ms", type=int, default=120_000)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            require(not os.path.lexists(args.output), "evidence_destination_exists")
            pairs = scope_pairs([parse_pair(pair) for pair in args.pair])
            reader = broker.TestnetReader(
                os.environ.get("BINANCE_TESTNET_API_KEY"),
                os.environ.get("BINANCE_TESTNET_API_SECRET"),
            )
            evidence = capture(reader, pairs, args.start_ms, args.end_ms)
            result = {
                "mode": MODE,
                "live_orders_enabled": False,
                "safe_to_submit": False,
                "evidence_sha256": broker.publish(args.output, evidence),
                "open_order_count": len(evidence["open_orders"]),
                "trade_count": len(evidence["trades"]),
                "order_trade_checks": order_trade_checks(evidence),
            }
            print(broker.canonical(result).decode("ascii"))
            return 0
        expected = read_evidence(args.expected, args.expected_sha256)
        observed = read_evidence(args.observed, args.observed_sha256)
        result = compare(expected, observed, max_age_ms=args.max_age_ms)
        print(broker.canonical(result).decode("ascii"))
        return (
            0
            if (
                result["scoped_evidence_matches"]
                and result["covered_open_order_checks_pass"]
                and result["all_open_orders_covered"]
            )
            else 2
        )
    except Exception:
        print("Testnet windowed evidence refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
