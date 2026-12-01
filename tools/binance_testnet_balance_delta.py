"""Offline balance-delta review of three pinned Spot Testnet observations.

Never contacts a broker, changes a ledger or authorizes order submission.
"""

import argparse
import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

MODE = "offline_testnet_balance_delta_review"


def overlap_matches(left, right):
    start = max(left["window_start_ms"], right["window_start_ms"])
    end = min(left["window_end_ms"], right["window_end_ms"])
    return [r for r in left["trades"] if start <= r["time_ms"] <= end] == [
        r for r in right["trades"] if start <= r["time_ms"] <= end
    ]


def totals(evidence):
    return {
        row["asset"]: window.atoms(row["free"]) + window.atoms(row["locked"])
        for row in evidence["balances"]
    }


def review(before, after, coverage):
    """Account totals versus returned scoped trades, not full broker reconciliation."""
    before, after, coverage = (window.validate(x) for x in (before, after, coverage))
    for other in (after, coverage):
        broker.require(
            all(before[k] == other[k] for k in ("account_ref", "pairs")),
            "account_or_scope_mismatch",
        )
    broker.require(
        before["finished_ms"] < after["started_ms"]
        and after["finished_ms"] < coverage["started_ms"],
        "capture_order_invalid",
    )
    broker.require(
        before["account_update_ms"] <= after["account_update_ms"] <= coverage["account_update_ms"],
        "account_time_regressed",
    )
    # Account reads are not atomic. Exclude both capture intervals plus the
    # allowed provider/local clock skew; never guess which boundary fills count.
    skew = broker.MAX_CLOCK_SKEW_MS
    low = before["started_ms"] - skew
    start = before["finished_ms"] + skew
    end = after["started_ms"] - skew
    high = after["finished_ms"] + skew
    broker.require(0 < low <= start < end <= high, "capture_gap_too_short")
    broker.require(
        coverage["window_start_ms"] <= low and high <= coverage["window_end_ms"],
        "incomplete_boundary_coverage",
    )
    for left, right in ((before, after), (before, coverage), (after, coverage)):
        broker.require(overlap_matches(left, right), "overlapping_trade_evidence_changed")
    # Trade identities are immutable within an account and symbol, even
    # when contradictory timestamps put their records in disjoint windows.
    seen_trades = {}
    for evidence in (before, after, coverage):
        for row in evidence["trades"]:
            identity = (row["symbol"], row["trade_id"])
            broker.require(
                seen_trades.setdefault(identity, row) == row,
                "trade_identity_changed",
            )
    interior = [row for row in coverage["trades"] if start < row["time_ms"] < end]
    boundary = [
        row
        for row in coverage["trades"]
        if low <= row["time_ms"] <= start or end <= row["time_ms"] <= high
    ]
    flows = window.flows({**coverage, "trades": interior})
    left, right = totals(before), totals(after)
    assets = sorted(left.keys() | right.keys() | flows.keys())
    rows = []
    for asset in assets:
        actual = right.get(asset, 0) - left.get(asset, 0)
        flow = flows.get(asset, "0")
        predicted = window.atoms(flow.removeprefix("-")) * (-1 if flow.startswith("-") else 1)
        residual = actual - predicted
        if actual or predicted:
            rows.append(
                {
                    "asset": asset,
                    "balance_delta": window.decimal_atoms(actual),
                    "scoped_trade_flow": window.decimal_atoms(predicted),
                    "unexplained_delta": window.decimal_atoms(residual),
                }
            )
    symbols = {pair["symbol"] for pair in before["pairs"]}
    unscoped = sum(
        row["symbol"] not in symbols
        for evidence in (before, after, coverage)
        for row in evidence["open_orders"]
    )
    flags_changed = any(
        before["account_flags"] != evidence["account_flags"] for evidence in (after, coverage)
    )
    matches = all(row["unexplained_delta"] == "0" for row in rows)
    return {
        "version": 1,
        "mode": MODE,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "authentication_reverified": False,
        "atomic_broker_snapshot": False,
        "history_complete": False,
        "full_ledger_reconciled": False,
        "freshness_verified": False,
        "before_sha256": hashlib.sha256(broker.canonical(before)).hexdigest(),
        "after_sha256": hashlib.sha256(broker.canonical(after)).hexdigest(),
        "coverage_sha256": hashlib.sha256(broker.canonical(coverage)).hexdigest(),
        "interior_trade_count": len(interior),
        "boundary_trade_count": len(boundary),
        "unscoped_open_order_observations": unscoped,
        "account_flags_changed": flags_changed,
        "scoped_balance_delta_matches": matches,
        "scoped_review_pass": matches and not boundary and not unscoped and not flags_changed,
        "asset_deltas": rows,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("before", "after", "coverage"):
        parser.add_argument(f"--{field}", type=Path, required=True)
        parser.add_argument(f"--{field}-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        inputs = [
            window.read_evidence(getattr(args, field), getattr(args, f"{field}_sha256"))
            for field in ("before", "after", "coverage")
        ]
        report = review(*inputs)
        receipt = {
            "mode": MODE,
            "safe_to_submit": False,
            "scoped_review_pass": report["scoped_review_pass"],
            "report_sha256": broker.publish(args.output, report),
        }
        print(broker.canonical(receipt).decode("ascii"))
        return 0 if report["scoped_review_pass"] else 2
    except (OSError, ValueError, TypeError, KeyError):
        print("Offline balance-delta review refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
