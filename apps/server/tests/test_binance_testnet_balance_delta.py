"""Network-free balance-delta review regression tests."""

import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_balance_delta as delta
from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

T = 1_800_000_000_000
PAIRS = [{"base": "BTC", "quote": "USDT", "symbol": "BTCUSDT"}]


def observation(start, end, lo, hi, balances, trades=()):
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
        "window_start_ms": T + lo,
        "window_end_ms": T + hi,
        "started_ms": T + start,
        "finished_ms": T + end,
        "account_ref": "a" * 64,
        "account_update_ms": T + start,
        "account_flags": {"canTrade": True, "canWithdraw": False, "canDeposit": True},
        "balances": broker.normalize_balances(balances),
        "open_orders": [],
        "trades": list(trades),
    }


def balance(asset, free, locked="0"):
    return {"asset": asset, "free": free, "locked": locked}


def trade(stamp=20_000, trade_id=1):
    return {
        "symbol": "BTCUSDT",
        "trade_id": trade_id,
        "order_id": 2,
        "price": "10",
        "qty": "1",
        "quote_qty": "10",
        "fee": "0.000000000000000001",
        "fee_asset": "BNB",
        "time_ms": T + stamp,
        "buyer": True,
        "maker": False,
    }


def fixtures():
    opening = [balance("USDT", "100"), balance("BNB", "1")]
    closing = [
        balance("USDT", "80", "10"),
        balance("BTC", "1"),
        balance("BNB", "0.999999999999999999"),
    ]
    before = observation(0, 100, -20_000, -10_000, opening)
    after = observation(40_000, 40_100, 5_000, 30_000, closing, [trade()])
    coverage = observation(60_000, 60_100, -2_000, 45_000, closing, [trade()])
    return before, after, coverage


class TestBalanceDelta(unittest.TestCase):
    def test_exact_delta_includes_locked_funds_and_third_asset_fee(self):
        report = delta.review(*fixtures())
        self.assertTrue(report["scoped_review_pass"])
        self.assertFalse(report["full_ledger_reconciled"])
        self.assertFalse(report["safe_to_submit"])
        fees = next(row for row in report["asset_deltas"] if row["asset"] == "BNB")
        self.assertEqual(fees["balance_delta"], "-0.000000000000000001")
        self.assertEqual(fees["unexplained_delta"], "0")

    def test_unexplained_asset_change_fails(self):
        before, after, coverage = fixtures()
        after["balances"].append(balance("XRP", "2"))
        report = delta.review(before, after, coverage)
        self.assertFalse(report["scoped_review_pass"])
        row = next(row for row in report["asset_deltas"] if row["asset"] == "XRP")
        self.assertEqual(row["unexplained_delta"], "2")

    def test_boundary_trade_blocks_even_when_interior_totals_match(self):
        before, after, coverage = fixtures()
        coverage["trades"].append(trade(100, 2))
        report = delta.review(before, after, coverage)
        self.assertTrue(report["scoped_balance_delta_matches"])
        self.assertEqual(report["boundary_trade_count"], 1)
        self.assertFalse(report["scoped_review_pass"])

    def test_scope_overlap_and_coverage_refuse(self):
        for kind in ("account", "coverage", "overlap", "time", "flags"):
            before, after, coverage = copy.deepcopy(fixtures())
            if kind == "account":
                coverage["account_ref"] = "b" * 64
            elif kind == "coverage":
                coverage["window_start_ms"] = T
            elif kind == "overlap":
                coverage["trades"] = []
            elif kind == "time":
                coverage["account_update_ms"] = T - 1
            else:
                after["account_flags"]["canTrade"] = False
                self.assertFalse(delta.review(before, after, coverage)["scoped_review_pass"])
                continue
            with self.assertRaises(broker.Refused):
                delta.review(before, after, coverage)

    def test_immutable_trade_identity_across_disjoint_windows(self):
        before, after, coverage = fixtures()
        before["trades"] = [trade(-15_000)]
        with self.assertRaisesRegex(broker.Refused, "trade_identity_changed"):
            delta.review(before, after, coverage)

    def test_coverage_account_flag_change_blocks(self):
        before, after, coverage = fixtures()
        coverage["account_flags"]["canWithdraw"] = True
        report = delta.review(before, after, coverage)
        self.assertTrue(report["scoped_balance_delta_matches"])
        self.assertTrue(report["account_flags_changed"])
        self.assertFalse(report["scoped_review_pass"])

    def test_unscoped_open_order_in_coverage_blocks(self):
        before, after, coverage = fixtures()
        coverage["open_orders"] = [
            {
                "symbol": "ETHUSDT",
                "order_id": 42,
                "side": "BUY",
                "type": "LIMIT",
                "status": "NEW",
                "price": "1",
                "original_qty": "1",
                "filled_qty": "0",
                "cumulative_quote_qty": "0",
                "stop_price": "0",
                "iceberg_qty": "0",
                "created_ms": T + 50_000,
                "updated_ms": T + 50_000,
            }
        ]
        report = delta.review(before, after, coverage)
        self.assertTrue(report["scoped_balance_delta_matches"])
        self.assertEqual(report["unscoped_open_order_observations"], 1)
        self.assertFalse(report["scoped_review_pass"])

    def test_cli_digest_mismatch_and_exclusive_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = []
            for field, data in zip(("before", "after", "coverage"), fixtures()):
                path = root / f"{field}.json"
                raw = broker.canonical(data)
                path.write_bytes(raw)
                args.extend((f"--{field}", str(path)))
                args.extend((f"--{field}-sha256", hashlib.sha256(raw).hexdigest()))
            output = root / "report.json"
            args.extend(("--output", str(output)))
            bad = list(args)
            bad[3] = "f" * 64
            self.assertEqual(delta.main(bad), 2)
            self.assertFalse(output.exists())
            self.assertEqual(delta.main(args), 0)
            saved = output.read_bytes()
            self.assertEqual(delta.main(args), 2)
            self.assertEqual(output.read_bytes(), saved)


if __name__ == "__main__":
    unittest.main()
