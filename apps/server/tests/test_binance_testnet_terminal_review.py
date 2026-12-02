"""Offline terminal subset verification, with exact synthetic amounts and times."""

import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_order_evidence as terminal
from tools import binance_testnet_readonly as broker
from tools import binance_testnet_terminal_review as review
from tools import binance_testnet_window as window

T = 1_800_000_000_000
PAIR = {"base": "BTC", "quote": "USDT", "symbol": "BTCUSDT"}
LOOKUP = {"symbol": "BTCUSDT", "order_id": 2}


def observation(start, end, lo, hi, balances, trades):
    return {
        "version": 1,
        "mode": window.MODE,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "key_permissions_verified": False,
        "history_complete": False,
        "atomic_broker_snapshot": False,
        "observation": "two_equal_bounded_window_reads",
        "pairs": [PAIR],
        "window_start_ms": T + lo,
        "window_end_ms": T + hi,
        "started_ms": T + start,
        "finished_ms": T + end,
        "account_ref": "a" * 64,
        "account_update_ms": T + start,
        "account_flags": {"canTrade": True, "canWithdraw": False, "canDeposit": True},
        "balances": broker.normalize_balances(balances),
        "open_orders": [],
        "trades": trades,
    }


def balance(asset, free):
    return {"asset": asset, "free": free, "locked": "0"}


def fixtures():
    trade = {
        **LOOKUP,
        "trade_id": 1,
        "price": "10",
        "qty": "1",
        "quote_qty": "10",
        "fee": "0",
        "fee_asset": "BTC",
        "time_ms": T + 20_000,
        "buyer": True,
        "maker": False,
    }
    before = observation(0, 100, -20_000, -10_000, [balance("USDT", "100")], [])
    balances = [balance("USDT", "90"), balance("BTC", "1")]
    after = observation(40_000, 40_100, 5_000, 30_000, balances, [trade])
    coverage = observation(60_000, 60_100, -2_000, 45_000, balances, [trade])
    order = {
        **LOOKUP,
        "status": "FILLED",
        "side": "BUY",
        "type": "LIMIT",
        "price": "10",
        "original_qty": "1",
        "filled_qty": "1",
        "cumulative_quote_qty": "10",
        "stop_price": "0",
        "iceberg_qty": "0",
        "created_ms": T + 15_000,
        "updated_ms": T + 20_000,
    }
    evidence = {
        "version": 1,
        "mode": terminal.MODE,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "key_permissions_verified": False,
        "history_complete": False,
        "atomic_broker_snapshot": False,
        "account_ref": "a" * 64,
        "account_update_ms": T + 60_000,
        "started_ms": T + 70_000,
        "finished_ms": T + 70_100,
        "lookups": [LOOKUP],
        "orders": [order],
    }
    return before, after, coverage, evidence


class TerminalReviewTests(unittest.TestCase):
    def test_filled_order_matches_guarded_trade_and_balance(self):
        result = review.review(*fixtures())
        self.assertTrue(result["balance_scope_matches"])
        self.assertTrue(result["terminal_subset_matches"])
        self.assertTrue(result["balance_and_terminal_subset_match"])
        self.assertEqual(result["terminal_orders_matched"], 1)
        self.assertFalse(result["terminal_order_history_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_balance_can_match_while_terminal_quote_or_side_disagrees(self):
        for changes in ({"cumulative_quote_qty": "11"}, {"side": "SELL"}):
            before, after, coverage, evidence = fixtures()
            evidence["orders"][0].update(changes)
            result = review.review(before, after, coverage, evidence)
            self.assertTrue(result["balance_scope_matches"])
            self.assertFalse(result["balance_and_terminal_subset_match"])

    def test_partial_then_cancel_matches_only_delta_since_opening(self):
        before, after, coverage, evidence = fixtures()
        closing = evidence["orders"][0]
        closing.update(
            status="CANCELED",
            original_qty="3",
            filled_qty="2",
            cumulative_quote_qty="20",
            created_ms=T - 30_000,
        )
        opening = copy.deepcopy(closing)
        opening.update(
            status="PARTIALLY_FILLED",
            filled_qty="1",
            cumulative_quote_qty="10",
            updated_ms=T - 15_000,
        )
        before["open_orders"] = [opening]
        result = review.review(before, after, coverage, evidence)
        self.assertTrue(result["balance_and_terminal_subset_match"])
        closing["price"] = "11"
        result = review.review(before, after, coverage, evidence)
        self.assertFalse(result["terminal_subset_matches"])

    def test_rejects_wrong_account_scope_and_stale_or_still_open_order(self):
        for kind in ("account", "scope", "time", "still_open"):
            before, after, coverage, evidence = fixtures()
            if kind == "account":
                evidence["account_ref"] = "b" * 64
            elif kind == "scope":
                evidence["lookups"] = [{"symbol": "BTCUSDT", "order_id": 3}]
                evidence["orders"][0]["order_id"] = 3
            elif kind == "time":
                evidence["started_ms"] = T + 60_100
            else:
                row = copy.deepcopy(evidence["orders"][0])
                row.update(status="PARTIALLY_FILLED", original_qty="2")
                coverage["open_orders"] = [row]
            with self.subTest(kind=kind), self.assertRaises(broker.Refused):
                review.review(before, after, coverage, evidence)

    def test_terminal_after_guarded_interval_is_not_reconciled(self):
        before, after, coverage, evidence = fixtures()
        evidence["orders"][0]["updated_ms"] = T + 39_000
        result = review.review(before, after, coverage, evidence)
        self.assertFalse(result["terminal_subset_matches"])

    def test_cli_pins_four_inputs_and_never_overwrites_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = []
            for name, value in zip(("before", "after", "coverage", "terminal"), fixtures()):
                path = root / f"{name}.json"
                sha = broker.publish(path, value)
                args.extend([f"--{name}", str(path), f"--{name}-sha256", sha])
            output = root / "review.json"
            args.extend(["--output", str(output)])
            bad = list(args)
            bad[15] = "0" * 64
            self.assertEqual(review.main(bad), 2)
            self.assertFalse(output.exists())
            self.assertEqual(review.main(args), 0)
            original = output.read_bytes()
            self.assertTrue(broker.decode(original)["balance_and_terminal_subset_match"])
            self.assertEqual(review.main(args), 2)
            self.assertEqual(output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
