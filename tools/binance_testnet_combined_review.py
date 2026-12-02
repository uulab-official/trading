"""Offline combined review of pinned Testnet balance, visible and terminal orders.

No transport, authentication or execution authorization. Recompute from source
observations, not from arbitrary precomputed reports supplied to the CLI.
"""

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MODE = "offline_testnet_combined_scoped_review"
HASH = re.compile(r"[0-9a-f]{64}\Z")
DIGEST_FIELDS = ("before_sha256", "after_sha256", "coverage_sha256")
ORDER_COUNTS = (
    "matched",
    "mismatched",
    "unscoped",
    "terminal_order_unverified",
    "opening_order_unverified",
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def count(value):
    require(type(value) is int and value >= 0, "invalid_count")
    return value


def flag(value):
    require(type(value) is bool, "invalid_flag")
    return value


def digest(value):
    require(isinstance(value, str) and HASH.fullmatch(value), "invalid_digest")
    return value


def check_non_authorizing(report, mode, extra_flags=()):
    require(isinstance(report, dict), "invalid_report")
    require(type(report["version"]) is int and report["version"] == 1, "invalid_version")
    require(report["mode"] == mode, "wrong_report_mode")
    for name in (
        "live_orders_enabled",
        "safe_to_submit",
        "operational_approval",
        "authentication_reverified",
        "full_ledger_reconciled",
        "history_complete",
        "terminal_order_history_verified",
        *extra_flags,
    ):
        require(report[name] is False, "unsafe_report_flag")


def combine_reports(balance, terminal=None, *, expected_digests, visible_count):
    """Combine internally recomputed reports; digest equality is not proof of origin."""
    check_non_authorizing(
        balance, "offline_testnet_balance_delta_review", ("atomic_broker_snapshot",)
    )
    required = set(DIGEST_FIELDS)
    if terminal is not None:
        required.add("terminal_sha256")
    require(set(expected_digests) == required, "unexpected_digest_scope")
    for field in DIGEST_FIELDS:
        require(digest(balance[field]) == digest(expected_digests[field]), "input_digest_mismatch")
    visible_count = count(visible_count)
    interior = count(balance["interior_trade_count"])
    boundary = count(balance["boundary_trade_count"])
    unscoped = count(balance["unscoped_open_order_observations"])
    flags_changed = flag(balance["account_flags_changed"])
    arithmetic = flag(balance["scoped_balance_delta_matches"])
    balance_ok = arithmetic and not boundary and not unscoped and not flags_changed
    require(flag(balance["scoped_review_pass"]) == balance_ok, "balance_decision_mismatch")
    checks = balance["visible_order_checks"]
    require(isinstance(checks, dict) and set(checks) == set(ORDER_COUNTS), "wrong_order_counts")
    checks = {name: count(checks[name]) for name in ORDER_COUNTS}
    missing = checks["terminal_order_unverified"]
    visible_ok = (
        checks["matched"] == visible_count
        and not checks["mismatched"]
        and not checks["unscoped"]
        and not checks["opening_order_unverified"]
    )
    original_order_pass = bool(interior) and not any(
        checks[name] for name in ORDER_COUNTS if name != "matched"
    )
    require(
        flag(balance["visible_order_review_pass"]) == original_order_pass,
        "order_decision_mismatch",
    )
    require(
        flag(balance["combined_review_pass"]) == (balance_ok and original_order_pass),
        "combined_decision_mismatch",
    )
    terminal_ok = missing == 0
    matched_terminal = 0
    if terminal is not None:
        require(missing > 0, "unnecessary_terminal_evidence")
        check_non_authorizing(terminal, "offline_testnet_terminal_subset_review")
        for field in (*DIGEST_FIELDS, "terminal_sha256"):
            require(
                digest(terminal[field]) == digest(expected_digests[field]),
                "terminal_input_digest_mismatch",
            )
        require(
            flag(terminal["balance_scope_matches"]) == balance_ok,
            "terminal_balance_decision_mismatch",
        )
        require(
            count(terminal["observed_interior_trade_count"]) == interior, "trade_count_mismatch"
        )
        require(
            count(terminal["remaining_visible_orders_unreviewed_here"]) == visible_count,
            "visible_scope_mismatch",
        )
        expected = count(terminal["terminal_orders_expected"])
        matched_terminal = count(terminal["terminal_orders_matched"])
        mismatched = count(terminal["terminal_orders_mismatched"])
        require(
            expected == missing and matched_terminal + mismatched == expected,
            "terminal_scope_mismatch",
        )
        terminal_ok = expected > 0 and mismatched == 0 and matched_terminal == expected
        require(
            flag(terminal["terminal_subset_matches"]) == terminal_ok, "terminal_decision_mismatch"
        )
        require(
            flag(terminal["balance_and_terminal_subset_match"]) == (balance_ok and terminal_ok),
            "terminal_combined_decision_mismatch",
        )
    blockers = []
    if not balance_ok:
        blockers.append("balance_or_scope_review_blocked")
    if not interior:
        blockers.append("no_observed_trade_activity")
    if not visible_ok:
        blockers.append("visible_order_review_blocked")
    if not terminal_ok:
        blockers.append("terminal_order_evidence_missing_or_mismatched")
    return {
        "version": 1,
        "mode": MODE,
        "decision": "blocked" if blockers else "scoped_consistent",
        "combined_scoped_review_pass": not blockers,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "authentication_reverified": False,
        "full_ledger_reconciled": False,
        "history_complete": False,
        "terminal_order_history_verified": False,
        "atomic_broker_snapshot": False,
        "freshness_verified": False,
        "input_digests": dict(expected_digests),
        "balance_scope_matches": balance_ok,
        "visible_order_scope_matches": visible_ok,
        "terminal_subset_resolved": terminal_ok,
        "interior_trade_count": interior,
        "visible_orders_observed": visible_count,
        "terminal_orders_required": missing,
        "terminal_orders_matched": matched_terminal,
        "visible_order_checks": checks,
        "blockers": blockers,
    }


def review(before, after, coverage, terminal_evidence=None, *, expected_digests):
    """Recompute each component from the same canonical, digest-pinned inputs."""
    from tools import binance_testnet_balance_delta as delta
    from tools import binance_testnet_readonly as broker

    items = dict(zip(DIGEST_FIELDS, (before, after, coverage)))
    if terminal_evidence is not None:
        items["terminal_sha256"] = terminal_evidence
    require(set(items) == set(expected_digests), "unexpected_digest_scope")
    for field, data in items.items():
        require(
            hashlib.sha256(broker.canonical(data)).hexdigest() == digest(expected_digests[field]),
            "input_digest_mismatch",
        )
    balance = delta.review(before, after, coverage)
    terminal_result = None
    if terminal_evidence is not None:
        from tools import binance_testnet_terminal_review as terminal_review

        terminal_result = terminal_review.review(before, after, coverage, terminal_evidence)
    return combine_reports(
        balance,
        terminal_result,
        expected_digests=expected_digests,
        visible_count=len(after["open_orders"]),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("before", "after", "coverage"):
        parser.add_argument(f"--{name}", required=True, type=Path)
        parser.add_argument(f"--{name}-sha256", required=True)
    parser.add_argument("--terminal", type=Path)
    parser.add_argument("--terminal-sha256")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        from tools import binance_testnet_readonly as broker
        from tools import binance_testnet_window as window

        require(
            (args.terminal is None) == (args.terminal_sha256 is None),
            "missing_terminal_digest_or_file",
        )
        destination = broker.preflight_destination(args.output)
        names = ("before", "after", "coverage")
        expected = {f"{name}_sha256": digest(getattr(args, f"{name}_sha256")) for name in names}
        inputs = [
            window.read_evidence(getattr(args, name), expected[f"{name}_sha256"]) for name in names
        ]
        evidence = None
        if args.terminal is not None:
            from tools import binance_testnet_order_evidence as terminal

            expected["terminal_sha256"] = digest(args.terminal_sha256)
            evidence = terminal.read_evidence(args.terminal, expected["terminal_sha256"])
        report = review(*inputs, evidence, expected_digests=expected)
        sha = broker.publish(destination, report)
        print(
            broker.canonical(
                {
                    "mode": MODE,
                    "decision": report["decision"],
                    "safe_to_submit": False,
                    "report_sha256": sha,
                }
            ).decode("ascii")
        )
        return 0 if report["combined_scoped_review_pass"] else 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ImportError):
        print("Offline combined review refused; no account was changed.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
