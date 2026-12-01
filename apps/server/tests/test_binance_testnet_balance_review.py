"""Network-free exact balance/fee deltas and observation boundary regressions."""

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_balance_review as review
from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

T0 = 1_800_000_000_000
PAIRS = [{"base": "BTC", "quote": "USDT", "symbol": "BTCUSDT"}]


def snapshot(stamp, balances):
    return {
        "version": 1,
        "mode": window.MODE,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "key_permissions_verified": False,
        "history_complete": False,
        "atomic_broker_snapshot": False,
        "observation": "two_equal_bounded_window_reads",
        "pairs": PAIRS,
        "window_start_ms": stamp - 10_000,
        "window_end_ms": stamp - 5000,
        "started_ms": stamp,
        "finished_ms": stamp + 100,
        "account_ref": "a" * 64,
        "account_update_ms": stamp - 100,
        "account_flags": {"canTrade": True, "canWithdraw": False, "canDeposit": True},
        "balances": balances,
        "open_orders": [],
        "trades": [],
    }


def fill(stamp=T0 + 20_000):
    return {
        "symbol": "BTCUSDT",
        "trade_id": 1,
        "order_id": 10,
        "price": "10",
        "qty": "1",
        "quote_qty": "10",
        "fee": "0.1",
        "fee_asset": "BNB",
        "time_ms": stamp,
        "buyer": True,
        "maker": True,
    }


def order(qty, quote, stamp):
    return {
        "symbol": "BTCUSDT",
        "order_id": 10,
        "side": "BUY",
        "type": "LIMIT",
        "status": "NEW" if qty == "0" else "PARTIALLY_FILLED",
        "price": "10",
        "original_qty": "2",
        "filled_qty": qty,
        "cumulative_quote_qty": quote,
        "stop_price": "0",
        "iceberg_qty": "0",
        "created_ms": T0 - 20_000,
        "updated_ms": stamp,
    }


class BalanceReviewTests(unittest.TestCase):
    def setUp(self):
        self.opening = snapshot(
            T0,
            [
                {"asset": "BNB", "free": "1", "locked": "0"},
                {"asset": "USDT", "free": "80", "locked": "20"},
            ],
        )
        self.opening["open_orders"] = [order("0", "0", T0 - 20_000)]
        self.closing = snapshot(
            T0 + 60_000,
            [
                {"asset": "BNB", "free": "0.9", "locked": "0"},
                {"asset": "BTC", "free": "1", "locked": "0"},
                {"asset": "USDT", "free": "80", "locked": "10"},
            ],
        )
        self.closing["open_orders"] = [order("1", "10", T0 + 20_000)]
        scope = review.bounds(self.opening, self.closing)
        self.history = snapshot(scope["earliest_history_capture_ms"], self.closing["balances"])
        self.history["window_start_ms"] = scope["start_ms"]
        self.history["window_end_ms"] = scope["end_ms"]
        self.history["trades"] = [fill()]
        self.history["open_orders"] = copy.deepcopy(self.closing["open_orders"])

    def result(self):
        return review.reconcile(self.opening, self.closing, self.history)

    def test_exact_net_balance_with_third_asset_commission_and_locked_funds(self):
        summary, details = self.result()
        self.assertTrue(summary["balance_arithmetic_matches"])
        self.assertEqual(summary["decision"], "scoped_consistent")
        self.assertEqual(summary["open_order_checks"]["matched"], 1)
        self.assertFalse(summary["full_ledger_reconciled"])
        self.assertFalse(summary["safe_to_submit"])
        self.assertEqual(
            {row["asset"]: row["returned_trade_flow"] for row in details},
            {"BNB": "-0.1", "BTC": "1", "USDT": "-10"},
        )
        self.assertTrue(all(row["unexplained_residual"] == "0" for row in details))

    def test_unexplained_balance_change_and_order_delta_block_review(self):
        self.closing["balances"][2]["free"] = "79.999999999999999999"
        self.closing["open_orders"][0]["cumulative_quote_qty"] = "9"
        summary, details = self.result()
        self.assertEqual(summary["decision"], "blocked")
        self.assertEqual(summary["unexplained_asset_count"], 1)
        self.assertEqual(details[-1]["unexplained_residual"], "-0.000000000000000001")
        self.assertIn("visible_order_fill_delta_mismatch", summary["reasons"])

    def test_disappeared_order_requires_terminal_evidence_even_when_balances_match(self):
        self.closing["open_orders"] = []
        summary, _ = self.result()
        self.assertTrue(summary["balance_arithmetic_matches"])
        self.assertIn("terminal_order_evidence_missing", summary["reasons"])
        self.assertEqual(summary["decision"], "blocked")

    def test_no_trades_are_not_proof_of_reconciliation(self):
        self.closing["balances"] = copy.deepcopy(self.opening["balances"])
        self.closing["open_orders"] = copy.deepcopy(self.opening["open_orders"])
        self.history["trades"] = []
        summary, _ = self.result()
        self.assertTrue(summary["balance_arithmetic_matches"])
        self.assertIn("no_observed_trade_activity", summary["reasons"])

    def test_boundary_trade_and_incomplete_history_are_refused(self):
        self.history["trades"] = [fill(T0 + 50)]
        with self.assertRaisesRegex(broker.Refused, "trade_in_ambiguous_observation_boundary"):
            self.result()
        self.history["trades"] = [fill()]
        self.history["window_start_ms"] += 1
        with self.assertRaisesRegex(broker.Refused, "history_does_not_cover"):
            self.result()

    def test_overlapping_retained_query_revision_is_refused(self):
        revised = fill(T0 + 51_000)
        self.closing["trades"] = [revised]
        with self.assertRaisesRegex(broker.Refused, "retained_trade_history_changed"):
            self.result()

    def test_scope_and_regressing_account_identity_are_refused(self):
        self.history["account_ref"] = "b" * 64
        with self.assertRaises(broker.Refused):
            self.result()
        self.history["account_ref"] = "a" * 64
        self.closing["account_update_ms"] = self.opening["account_update_ms"] - 1
        with self.assertRaises(broker.Refused):
            self.result()

    def test_cli_pins_all_three_private_inputs_and_never_overwrites_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = ["reconcile"]
            for label, data in (
                ("opening", self.opening),
                ("closing", self.closing),
                ("history", self.history),
            ):
                path = root / f"{label}.json"
                digest = broker.publish(path, data)
                args.extend([f"--{label}", str(path), f"--{label}-sha256", digest])
            output = root / "review.json"
            args.extend(["--private-output", str(output)])
            self.assertEqual(review.main(args), 0)
            raw = output.read_bytes()
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(review.main(args), 3)
            self.assertEqual(output.read_bytes(), raw)
            (root / "history.json").write_bytes((root / "history.json").read_bytes() + b" ")
            args[-1] = str(root / "other.json")
            self.assertEqual(review.main(args), 3)
            self.assertFalse((root / "other.json").exists())


if __name__ == "__main__":
    unittest.main()
