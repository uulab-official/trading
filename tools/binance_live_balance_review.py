"""Draft read-only pre-order balance evidence and exact asset-delta review.

No live order transmission, journal mutation, or automated trading approval.
"""

import argparse
import os
import stat
import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker

MODE = "draft_live_spot_preorder_balance"
SCALE = 10**18


def require(condition, reason):
    broker.require(condition, reason)


def decimal_text(value):
    scaled = Fraction(value) * SCALE
    require(scaled.denominator == 1, "decimal_scale_exceeded")
    number = scaled.numerator
    sign = "-" if number < 0 else ""
    whole, fraction = divmod(abs(number), SCALE)
    suffix = "." + f"{fraction:018d}".rstrip("0") if fraction else ""
    return sign + str(whole) + suffix


def journal_view(path):
    info = Path(path).lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_journal")
    return live.order.OrderIntentJournal.open_existing_readonly(path)


def validate_account(account, observed_ms):
    require(
        isinstance(account, dict)
        and set(account) == {"account_ref", "account_update_ms", "account_flags", "balances"},
        "invalid_balance_account",
    )
    broker.digest(account["account_ref"])
    broker.timestamp(account["account_update_ms"], observed_ms, allow_zero=True)
    flags = account["account_flags"]
    require(
        isinstance(flags, dict) and set(flags) == {"canTrade", "canWithdraw", "canDeposit"},
        "invalid_account_flags",
    )
    for flag in flags.values():
        broker.boolean(flag)
    require(
        broker.normalize_balances(account["balances"]) == account["balances"],
        "noncanonical_balance_rows",
    )
    return account


def validate_baseline(value, plan, plan_sha):
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "version",
            "mode",
            "plan_sha256",
            "started_ms",
            "finished_ms",
            "account",
            "all_symbol_open_orders_empty",
            "matching_order_sent",
            "live_automation_approved",
        }
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == MODE
        and value["plan_sha256"] == plan_sha
        and value["all_symbol_open_orders_empty"] is True
        and value["matching_order_sent"] is False
        and value["live_automation_approved"] is False,
        "invalid_preorder_balance",
    )
    start = broker.integer(value["started_ms"], plan["created_ms"], plan["expires_ms"])
    finish = broker.integer(value["finished_ms"], start, plan["expires_ms"])
    require(finish - start <= broker.MAX_CAPTURE_MS, "capture_budget")
    account = validate_account(value["account"], finish)
    require(account["account_ref"] == plan["account_ref"], "account_binding_mismatch")
    return value


def read_baseline(path, sha, plan, plan_sha):
    raw = broker.read_evidence_bytes(path, broker.digest(sha))
    value = broker.decode(raw)
    require(broker.canonical(value) == raw, "noncanonical_preorder_balance")
    return validate_baseline(value, plan, plan_sha)


def capture_baseline(client, *, plan_path, plan_sha256, journal_path):
    plan = live.read_plan(plan_path, plan_sha256)
    journal = journal_view(journal_path)
    require(journal.audit_integrity()["intent_count"] == 0, "unused_journal_required")
    start = client.check_clock()
    require(plan["created_ms"] <= start <= plan["expires_ms"], "expired_live_plan")

    def observe():
        account = client.account()
        require(account["account_ref"] == plan["account_ref"], "account_binding_mismatch")
        require(
            client._request("GET", "/api/v3/openOrders") == [],
            "existing_open_orders",
        )
        return account

    first = observe()
    second = observe()
    finish = client.check_clock()
    require(first == second, "observations_changed_during_capture")
    require(journal.audit_integrity()["intent_count"] == 0, "journal_changed_during_capture")
    require(live.read_plan(plan_path, plan_sha256) == plan, "plan_changed_during_capture")
    return validate_baseline(
        {
            "version": 1,
            "mode": MODE,
            "plan_sha256": plan_sha256,
            "started_ms": start,
            "finished_ms": finish,
            "account": second,
            "all_symbol_open_orders_empty": True,
            "matching_order_sent": False,
            "live_automation_approved": False,
        },
        plan,
        plan_sha256,
    )


def amounts(account):
    return {
        row["asset"]: Fraction(row["free"]) + Fraction(row["locked"]) for row in account["balances"]
    }


def compare(baseline, after, observed, expected_deltas, *, observed_ms):
    """Compare all nonzero assets, not just the two traded currencies."""
    before = baseline["account"]
    validate_account(before, baseline["finished_ms"])
    validate_account(after, observed_ms)
    require(before["account_ref"] == after["account_ref"], "account_binding_mismatch")
    require(
        before["account_update_ms"] <= after["account_update_ms"],
        "account_update_regressed",
    )
    # Include a conservative exchange/local clock separation before the order.
    require(
        baseline["finished_ms"] + broker.MAX_CLOCK_SKEW_MS < observed["created_ms"],
        "baseline_not_strictly_before_order",
    )
    require(observed["updated_ms"] <= observed_ms, "future_order_update")
    require(
        after["account_update_ms"] >= observed["updated_ms"],
        "post_order_account_update_unverified",
    )
    old, new = amounts(before), amounts(after)
    expected = {broker.asset(key): Fraction(value) for key, value in expected_deltas.items()}
    rows = []
    for asset in sorted(old.keys() | new.keys() | expected.keys()):
        previous = old.get(asset, Fraction(0))
        current = new.get(asset, Fraction(0))
        delta = current - previous
        target = expected.get(asset, Fraction(0))
        rows.append(
            {
                "asset": asset,
                "before_total": decimal_text(previous),
                "after_total": decimal_text(current),
                "expected_delta": decimal_text(target),
                "observed_delta": decimal_text(delta),
                "difference": decimal_text(delta - target),
                "matches": delta == target,
            }
        )
    flags_equal = before["account_flags"] == after["account_flags"]
    return {
        "scope": "all_observed_spot_asset_totals_free_plus_locked",
        "rows": rows,
        "account_flags_match": flags_equal,
        "observed_balance_deltas_match": flags_equal and all(row["matches"] for row in rows),
        "other_account_activity_excluded": False,
        "atomic_broker_snapshot": False,
        "full_ledger_reconciled": False,
        "safe_to_submit": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live-readonly", required=True, action="store_true")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        target = broker.preflight_destination(args.output)
        journal = args.journal.resolve(strict=True)
        require(
            target
            not in {
                Path(str(journal) + suffix) for suffix in ("", "-wal", "-shm", "-journal", ".STOP")
            },
            "output_path_conflict",
        )
        client = live.ReadOnlyEvidenceClient(
            os.environ.get("BINANCE_LIVE_API_KEY"), os.environ.get("BINANCE_LIVE_API_SECRET")
        )
        value = capture_baseline(
            client,
            plan_path=args.plan,
            plan_sha256=args.plan_sha256,
            journal_path=args.journal,
        )
        digest = broker.publish(target, value)
        print(
            broker.canonical(
                {
                    "baseline_sha256": digest,
                    "matching_order_sent": False,
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Read-only balance baseline refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
