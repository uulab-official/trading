"""Offline Spot Testnet balance-delta review from three pinned observations.

No credential access or network calls. This cannot prove complete broker
history, authenticate evidence, approve a strategy or enable orders.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

GUARD_MS = broker.MAX_CLOCK_SKEW_MS


def require(condition, reason):
    broker.require(condition, reason)


def bounds(opening, closing):
    opening = window.validate(opening)
    closing = window.validate(closing)
    require(
        opening["account_ref"] == closing["account_ref"]
        and opening["pairs"] == closing["pairs"],
        "account_or_scope_mismatch",
    )
    require(
        opening["finished_ms"] + GUARD_MS < closing["started_ms"] - GUARD_MS - 1,
        "ambiguous_observation_interval",
    )
    require(
        opening["account_update_ms"] <= closing["account_update_ms"],
        "account_time_regressed",
    )
    start = broker.integer(opening["started_ms"] - GUARD_MS, 1)
    end = broker.integer(closing["finished_ms"] + GUARD_MS, start)
    require(end - start < broker.MAX_WINDOW_MS, "reconciliation_window_too_large")
    return {
        "mode": "testnet_balance_review_window",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "pairs": opening["pairs"],
        "start_ms": start,
        "end_ms": end,
        "earliest_history_capture_ms": end + window.WINDOW_GRACE_MS,
        "first_unambiguous_trade_ms": opening["finished_ms"] + GUARD_MS + 1,
        "last_unambiguous_trade_ms": closing["started_ms"] - GUARD_MS - 1,
    }


def totals(data):
    return {
        item["asset"]: window.atoms(item["free"]) + window.atoms(item["locked"])
        for item in data["balances"]
    }


def signed_atoms(text):
    return -window.atoms(text[1:]) if text.startswith("-") else window.atoms(text)


def trade_identity(row):
    return row["symbol"], row["trade_id"]


def overlap_check(left, right):
    """A repeated query of the same interval must agree exactly."""
    lo = max(left["window_start_ms"], right["window_start_ms"])
    hi = min(left["window_end_ms"], right["window_end_ms"])
    if lo > hi:
        return
    a = {trade_identity(row): row for row in left["trades"] if lo <= row["time_ms"] <= hi}
    b = {trade_identity(row): row for row in right["trades"] if lo <= row["time_ms"] <= hi}
    require(a == b, "retained_trade_history_changed")


def open_order_deltas(opening, closing, trades, first_trade_ms):
    """Compare the visible order deltas, without inventing terminal orders.

    An order disappearing from openOrders needs separate terminal-order
    evidence, even if the balance flow happens to match.
    """
    scope = {pair["symbol"] for pair in opening["pairs"]}
    old = {(row["symbol"], row["order_id"]): row for row in opening["open_orders"]}
    new = {(row["symbol"], row["order_id"]): row for row in closing["open_orders"]}
    by_order = {}
    for row in trades:
        by_order.setdefault((row["symbol"], row["order_id"]), []).append(row)
    checks = {
        "matched": 0,
        "mismatched": 0,
        "unscoped": 0,
        "terminal_order_unverified": 0,
        "opening_order_unverified": 0,
    }
    terms = ("side", "type", "price", "original_qty", "stop_price", "iceberg_qty", "created_ms")
    for key in sorted(old.keys() | new.keys()):
        before = old.get(key)
        after = new.get(key)
        if key[0] not in scope:
            checks["unscoped"] += 1
            continue
        if after is None:
            checks["terminal_order_unverified"] += 1
            continue
        if before is None and after["created_ms"] < first_trade_ms:
            checks["opening_order_unverified"] += 1
            continue
        if before is not None and (
            any(before[field] != after[field] for field in terms)
            or before["updated_ms"] > after["updated_ms"]
        ):
            checks["mismatched"] += 1
            continue
        before_qty = 0 if before is None else window.atoms(before["filled_qty"])
        before_quote = 0 if before is None else window.atoms(before["cumulative_quote_qty"])
        delta_qty = window.atoms(after["filled_qty"]) - before_qty
        delta_quote = window.atoms(after["cumulative_quote_qty"]) - before_quote
        rows = by_order.get(key, [])
        matched = (
            delta_qty >= 0
            and delta_quote >= 0
            and sum(window.atoms(row["qty"]) for row in rows) == delta_qty
            and sum(window.atoms(row["quote_qty"]) for row in rows) == delta_quote
            and all(
                row["buyer"] == (after["side"] == "BUY")
                and after["created_ms"] <= row["time_ms"] <= after["updated_ms"]
                for row in rows
            )
        )
        checks["matched" if matched else "mismatched"] += 1
    # Trades belonging to orders absent from both open-order snapshots
    # cannot establish the order's terminal lifecycle.
    checks["terminal_order_unverified"] += len(by_order.keys() - (old.keys() | new.keys()))
    return checks


def reconcile(opening, closing, history):
    scope = bounds(opening, closing)
    history = window.validate(history)
    require(
        history["account_ref"] == opening["account_ref"]
        and history["pairs"] == scope["pairs"],
        "account_or_scope_mismatch",
    )
    require(
        history["window_start_ms"] == scope["start_ms"]
        and history["window_end_ms"] == scope["end_ms"]
        and history["started_ms"] >= scope["earliest_history_capture_ms"],
        "history_does_not_cover_exact_guarded_interval",
    )
    require(
        closing["account_update_ms"] <= history["account_update_ms"],
        "account_time_regressed",
    )
    overlap_check(opening, closing)
    overlap_check(opening, history)
    overlap_check(closing, history)
    first = scope["first_unambiguous_trade_ms"]
    last = scope["last_unambiguous_trade_ms"]
    trades = history["trades"]
    require(
        all(first <= row["time_ms"] <= last for row in trades),
        "trade_in_ambiguous_observation_boundary",
    )
    # All balance assets are compared, not just the symbols requested.
    # Free/locked reallocations do not change total asset ownership.
    old = totals(opening)
    new = totals(closing)
    flow = {asset: signed_atoms(text) for asset, text in window.flows(history).items()}
    details = []
    for asset in sorted(old.keys() | new.keys() | flow.keys()):
        start = old.get(asset, 0)
        end = new.get(asset, 0)
        movement = flow.get(asset, 0)
        details.append(
            {
                "asset": asset,
                "opening_total": window.decimal_atoms(start),
                "closing_total": window.decimal_atoms(end),
                "observed_change": window.decimal_atoms(end - start),
                "returned_trade_flow": window.decimal_atoms(movement),
                "unexplained_residual": window.decimal_atoms(end - start - movement),
            }
        )
    residuals = sum(item["unexplained_residual"] != "0" for item in details)
    checks = open_order_deltas(opening, closing, trades, first)
    flags_changed = not (
        opening["account_flags"] == closing["account_flags"] == history["account_flags"]
    )
    reasons = []
    if residuals:
        reasons.append("unexplained_balance_changes")
    if flags_changed:
        reasons.append("account_flags_changed")
    if checks["mismatched"]:
        reasons.append("visible_order_fill_delta_mismatch")
    if checks["unscoped"]:
        reasons.append("unscoped_open_orders")
    if checks["terminal_order_unverified"]:
        reasons.append("terminal_order_evidence_missing")
    if checks["opening_order_unverified"]:
        reasons.append("opening_order_evidence_missing")
    if not trades:
        reasons.append("no_observed_trade_activity")
    summary = {
        "version": 1,
        "mode": "offline_testnet_balance_delta_review",
        "decision": "blocked" if reasons else "scoped_consistent",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "authentication_reverified": False,
        "full_ledger_reconciled": False,
        "history_complete": False,
        "atomic_broker_snapshot": False,
        "balance_arithmetic_matches": residuals == 0,
        "asset_count": len(details),
        "unexplained_asset_count": residuals,
        "scoped_trade_count": len(trades),
        "open_order_checks": checks,
        "reasons": reasons,
    }
    return summary, details


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("bounds", "reconcile"):
        action = sub.add_parser(command)
        for field in ("opening", "closing"):
            action.add_argument(f"--{field}", required=True, type=Path)
            action.add_argument(f"--{field}-sha256", required=True)
        if command == "reconcile":
            action.add_argument("--history", required=True, type=Path)
            action.add_argument("--history-sha256", required=True)
            action.add_argument("--private-output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        opening = window.read_evidence(args.opening, args.opening_sha256)
        closing = window.read_evidence(args.closing, args.closing_sha256)
        if args.command == "bounds":
            print(broker.canonical(bounds(opening, closing)).decode("ascii"))
            return 0
        historical = window.read_evidence(args.history, args.history_sha256)
        summary, details = reconcile(opening, closing, historical)
        receipt = broker.publish(
            args.private_output,
            {
                **summary,
                "opening_sha256": args.opening_sha256,
                "closing_sha256": args.closing_sha256,
                "history_sha256": args.history_sha256,
                "asset_details": details,
            },
        )
        print(broker.canonical({**summary, "review_sha256": receipt}).decode("ascii"))
        return 0 if summary["decision"] == "scoped_consistent" else 2
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        print("Testnet balance review refused; no account was changed.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
