"""Decision-combiner regressions without broker or network calls."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_combined_review as combined

DIGESTS = {
    "before_sha256": "1" * 64,
    "after_sha256": "2" * 64,
    "coverage_sha256": "3" * 64,
}
TERMINAL_DIGEST = "4" * 64
SAFETY = {
    "version": 1,
    "live_orders_enabled": False,
    "safe_to_submit": False,
    "operational_approval": False,
    "authentication_reverified": False,
    "full_ledger_reconciled": False,
    "history_complete": False,
    "terminal_order_history_verified": False,
}


def balance_report(
    *,
    visible=1,
    missing=1,
    trades=2,
    mismatch=0,
    unscoped=0,
    no_baseline=0,
    boundary=0,
    residual=False,
    flags_changed=False,
):
    balance_ok = not (residual or boundary or unscoped or flags_changed)
    order_ok = bool(trades) and not (missing or mismatch or unscoped or no_baseline)
    return {
        **SAFETY,
        **DIGESTS,
        "mode": "offline_testnet_balance_delta_review",
        "atomic_broker_snapshot": False,
        "freshness_verified": False,
        "interior_trade_count": trades,
        "boundary_trade_count": boundary,
        "unscoped_open_order_observations": unscoped,
        "account_flags_changed": flags_changed,
        "scoped_balance_delta_matches": not residual,
        "scoped_review_pass": balance_ok,
        "visible_order_review_pass": order_ok,
        "combined_review_pass": balance_ok and order_ok,
        "visible_order_checks": {
            "matched": visible,
            "mismatched": mismatch,
            "unscoped": unscoped,
            "terminal_order_unverified": missing,
            "opening_order_unverified": no_baseline,
        },
    }


def terminal_report(*, visible=1, expected=1, matched=1, trades=2, balance_ok=True):
    ok = expected > 0 and matched == expected
    return {
        **SAFETY,
        **DIGESTS,
        "mode": "offline_testnet_terminal_subset_review",
        "terminal_sha256": TERMINAL_DIGEST,
        "balance_scope_matches": balance_ok,
        "terminal_orders_expected": expected,
        "terminal_orders_matched": matched,
        "terminal_orders_mismatched": expected - matched,
        "terminal_subset_matches": ok,
        "balance_and_terminal_subset_match": balance_ok and ok,
        "remaining_visible_orders_unreviewed_here": visible,
        "observed_interior_trade_count": trades,
    }


def run(balance, terminal=None, *, visible=1):
    hashes = {**DIGESTS}
    if terminal is not None:
        hashes["terminal_sha256"] = TERMINAL_DIGEST
    return combined.combine_reports(
        balance, terminal, expected_digests=hashes, visible_count=visible
    )


class CombinedDecisionTests(unittest.TestCase):
    def test_mixed_visible_and_terminal_orders_pass_only_scoped_review(self):
        report = run(balance_report(), terminal_report())
        self.assertTrue(report["combined_scoped_review_pass"])
        self.assertEqual(report["decision"], "scoped_consistent")
        self.assertEqual(report["visible_orders_observed"], 1)
        self.assertEqual(report["terminal_orders_matched"], 1)
        self.assertEqual(report["blockers"], [])
        for field, value in SAFETY.items():
            if field != "version":
                self.assertIs(report[field], value)

    def test_missing_terminal_evidence_blocks(self):
        report = run(balance_report())
        self.assertFalse(report["combined_scoped_review_pass"])
        self.assertIn("terminal_order_evidence_missing_or_mismatched", report["blockers"])

    def test_visible_only_pass_without_terminal_input(self):
        report = run(balance_report(missing=0))
        self.assertTrue(report["combined_scoped_review_pass"])
        self.assertEqual(report["terminal_orders_required"], 0)
        self.assertFalse(report["terminal_order_history_verified"])

    def test_terminal_only_scope_pass(self):
        report = run(balance_report(visible=0), terminal_report(visible=0), visible=0)
        self.assertTrue(report["combined_scoped_review_pass"])

    def test_terminal_success_never_overrides_visible_order_blockers(self):
        for reason in ("mismatch", "no_baseline"):
            with self.subTest(reason=reason):
                balance = balance_report(visible=0, **{reason: 1})
                report = run(balance, terminal_report())
                self.assertFalse(report["combined_scoped_review_pass"])
                self.assertIn("visible_order_review_blocked", report["blockers"])

    def test_terminal_success_never_overrides_balance_or_boundary_failure(self):
        for reason in ("residual", "boundary", "flags_changed", "unscoped"):
            with self.subTest(reason=reason):
                value = 1 if reason in ("boundary", "unscoped") else True
                balance = balance_report(**{reason: value})
                report = run(balance, terminal_report(balance_ok=False))
                self.assertFalse(report["combined_scoped_review_pass"])
                self.assertIn("balance_or_scope_review_blocked", report["blockers"])

    def test_no_activity_cannot_pass(self):
        report = run(balance_report(missing=0, trades=0, visible=0), visible=0)
        self.assertFalse(report["combined_scoped_review_pass"])
        self.assertIn("no_observed_trade_activity", report["blockers"])

    def test_mismatched_terminal_fills_block(self):
        report = run(balance_report(), terminal_report(matched=0))
        self.assertFalse(report["terminal_subset_resolved"])
        self.assertFalse(report["combined_scoped_review_pass"])

    def test_terminal_scope_count_must_match(self):
        with self.assertRaisesRegex(ValueError, "terminal_scope_mismatch"):
            run(balance_report(), terminal_report(expected=2, matched=2))

    def test_each_of_four_digests_is_pinned(self):
        for field in (*DIGESTS, "terminal_sha256"):
            terminal = terminal_report()
            terminal[field] = "9" * 64
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "terminal_input_digest_mismatch"),
            ):
                run(balance_report(), terminal)
        balance = balance_report()
        balance["before_sha256"] = "9" * 64
        with self.assertRaisesRegex(ValueError, "input_digest_mismatch"):
            run(balance, terminal_report())

    def test_mismatching_trade_or_visible_scope_refuses(self):
        for field in ("remaining_visible_orders_unreviewed_here", "observed_interior_trade_count"):
            terminal = terminal_report()
            terminal[field] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                run(balance_report(), terminal)

    def test_invalid_flags_counts_and_contradictory_decisions_refuse(self):
        for field, value in (
            ("safe_to_submit", True),
            ("atomic_broker_snapshot", True),
            ("interior_trade_count", True),
            ("combined_review_pass", True),
            ("scoped_review_pass", False),
            ("version", True),
        ):
            balance = balance_report()
            balance[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                run(balance, terminal_report())
        terminal = terminal_report()
        terminal["terminal_subset_matches"] = False
        with self.assertRaisesRegex(ValueError, "terminal_decision_mismatch"):
            run(balance_report(), terminal)

    def test_unnecessary_terminal_input_refuses(self):
        with self.assertRaisesRegex(ValueError, "unnecessary_terminal_evidence"):
            run(balance_report(missing=0), terminal_report())

    def test_no_mutation_of_source_reports(self):
        balance, terminal = balance_report(), terminal_report()
        before = copy.deepcopy((balance, terminal))
        run(balance, terminal)
        self.assertEqual((balance, terminal), before)


if __name__ == "__main__":
    unittest.main()
