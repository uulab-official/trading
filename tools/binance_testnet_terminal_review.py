"""Review specific terminal order evidence against a guarded balance interval."""

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_balance_delta as delta
from tools import binance_testnet_order_evidence as terminal
from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

MODE = "offline_testnet_terminal_subset_review"
TERMS = ("side", "type", "price", "original_qty", "stop_price", "iceberg_qty", "created_ms")


def key(row):
    return row["symbol"], row["order_id"]


def matches_order(opening, closing, trades, start, end):
    """Match exact cumulative deltas, not the exchange's entire order lifecycle."""
    if not start < closing["updated_ms"] < end:
        return False
    if opening is None:
        if not start < closing["created_ms"] < end:
            return False
    elif (
        any(opening[field] != closing[field] for field in TERMS)
        or opening["updated_ms"] >= closing["updated_ms"]
    ):
        return False
    quantity = window.atoms(closing["filled_qty"])
    quote = window.atoms(closing["cumulative_quote_qty"])
    if opening is not None:
        quantity -= window.atoms(opening["filled_qty"])
        quote -= window.atoms(opening["cumulative_quote_qty"])
    return (
        quantity >= 0
        and quote >= 0
        and quantity == sum(window.atoms(row["qty"]) for row in trades)
        and quote == sum(window.atoms(row["quote_qty"]) for row in trades)
        and all(
            row["buyer"] == (closing["side"] == "BUY")
            and closing["created_ms"] <= row["time_ms"] <= closing["updated_ms"]
            and (opening is None or opening["updated_ms"] < row["time_ms"])
            for row in trades
        )
    )


def review(before, after, coverage, terminal_evidence):
    balance = delta.review(before, after, coverage)
    evidence = terminal.validate(terminal_evidence)
    broker.require(evidence["account_ref"] == before["account_ref"], "account_mismatch")
    broker.require(
        coverage["finished_ms"] < evidence["started_ms"]
        and coverage["account_update_ms"] <= evidence["account_update_ms"],
        "terminal_observation_order_invalid",
    )
    start = before["finished_ms"] + broker.MAX_CLOCK_SKEW_MS
    end = after["started_ms"] - broker.MAX_CLOCK_SKEW_MS
    scope = {pair["symbol"] for pair in before["pairs"]}
    old = {key(row): row for row in before["open_orders"] if row["symbol"] in scope}
    new = {key(row) for row in after["open_orders"]}
    later = {key(row) for row in coverage["open_orders"]}
    grouped = {}
    for row in coverage["trades"]:
        if start < row["time_ms"] < end:
            grouped.setdefault(key(row), []).append(row)
    needed = (old.keys() | grouped.keys()) - new
    observed = {key(row): row for row in evidence["orders"]}
    # Exact lookup scope, no unrelated terminal order can satisfy a missing one.
    broker.require(needed == observed.keys(), "terminal_lookup_scope_mismatch")
    broker.require(not (needed & later), "terminal_order_still_open_in_coverage")
    matched = sum(
        matches_order(old.get(order), observed[order], grouped.get(order, []), start, end)
        for order in sorted(needed)
    )
    subset_matches = bool(needed) and matched == len(needed)
    return {
        "version": 1,
        "mode": MODE,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "authentication_reverified": False,
        "full_ledger_reconciled": False,
        "terminal_order_history_verified": False,
        "history_complete": False,
        "before_sha256": balance["before_sha256"],
        "after_sha256": balance["after_sha256"],
        "coverage_sha256": balance["coverage_sha256"],
        "terminal_sha256": hashlib.sha256(broker.canonical(evidence)).hexdigest(),
        "balance_scope_matches": balance["scoped_review_pass"],
        "terminal_orders_expected": len(needed),
        "terminal_orders_matched": matched,
        "terminal_orders_mismatched": len(needed) - matched,
        "terminal_subset_matches": subset_matches,
        "balance_and_terminal_subset_match": balance["scoped_review_pass"] and subset_matches,
        "remaining_visible_orders_unreviewed_here": len(new & (old.keys() | grouped.keys())),
        "observed_interior_trade_count": balance["interior_trade_count"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("before", "after", "coverage", "terminal"):
        parser.add_argument(f"--{field}", type=Path, required=True)
        parser.add_argument(f"--{field}-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        inputs = [
            window.read_evidence(getattr(args, field), getattr(args, f"{field}_sha256"))
            for field in ("before", "after", "coverage")
        ]
        evidence = terminal.read_evidence(args.terminal, args.terminal_sha256)
        result = review(*inputs, evidence)
        receipt = {
            "mode": MODE,
            "safe_to_submit": False,
            "balance_and_terminal_subset_match": result["balance_and_terminal_subset_match"],
            "report_sha256": broker.publish(args.output, result),
        }
        print(broker.canonical(receipt).decode("ascii"))
        return 0 if result["balance_and_terminal_subset_match"] else 2
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Offline terminal subset review refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
