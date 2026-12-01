"""Network-free multi-symbol Testnet evidence and exact reconciliation tests."""

import copy
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker
from tools import binance_testnet_window as window

NOW = 1_800_000_000_000
START = NOW - 10_000
END = NOW - 5_000
PAIRS = [
    {"base": "BTC", "quote": "USDT", "symbol": "BTCUSDT"},
    {"base": "ETH", "quote": "USDT", "symbol": "ETHUSDT"},
]


def trade(symbol, trade_id, stamp, *, buyer=True, qty="1", quote="10", fee="0.1", fee_asset="BNB"):
    return {
        "symbol": symbol,
        "id": trade_id,
        "orderId": 1,
        "price": "10",
        "qty": qty,
        "quoteQty": quote,
        "commission": fee,
        "commissionAsset": fee_asset,
        "time": stamp,
        "isBuyer": buyer,
        "isMaker": False,
    }


def order(symbol):
    return {
        "symbol": symbol,
        "orderId": 1,
        "side": "BUY",
        "type": "LIMIT",
        "status": "PARTIALLY_FILLED",
        "price": "10",
        "origQty": "3",
        "executedQty": "2",
        "cummulativeQuoteQty": "20",
        "stopPrice": "0",
        "icebergQty": "0",
        "time": START,
        "updateTime": END,
    }


class Reader:
    secret = "B" * 64

    def __init__(self):
        self.calls = []
        self.account_calls = 0
        self.change_account = False
        self.orders = [order("BTCUSDT"), order("ETHUSDT")]
        self.trades = [
            trade("BTCUSDT", 10, START),
            trade("BTCUSDT", 99, END),
            trade("ETHUSDT", 10, START, fee_asset="ETH"),
            trade("ETHUSDT", 99, END, fee_asset="USDT"),
        ]

    def clock(self):
        return NOW

    def check_clock(self):
        return NOW

    def get(self, route, symbol=None, limit=None, **kwargs):
        self.calls.append((route, symbol, limit, kwargs))
        if route == "account":
            self.account_calls += 1
            return {
                "accountType": "SPOT",
                "uid": 123456,
                "updateTime": NOW - 1000,
                "canTrade": True,
                "canWithdraw": False,
                "canDeposit": True,
                "balances": [
                    {
                        "asset": "USDT",
                        "free": "99" if self.change_account and self.account_calls == 2 else "100",
                        "locked": "0",
                    }
                ],
            }
        if route == "openOrders":
            assert kwargs == {"all_symbols": True}
            return copy.deepcopy(self.orders)
        assert route == "myTrades"
        return [
            copy.deepcopy(row)
            for row in self.trades
            if row["symbol"] == symbol and kwargs["start_ms"] <= row["time"] <= kwargs["end_ms"]
        ][:limit]


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.reader = Reader()

    def capture(self):
        return window.capture(self.reader, PAIRS, START, END)

    def test_saturation_bisects_exact_windows_and_accepts_nonconsecutive_trade_ids(self):
        with patch.object(window, "PAGE_LIMIT", 2):
            data = self.capture()
        self.assertEqual(len(data["trades"]), 4)
        self.assertEqual(len([call for call in self.reader.calls if call[0] == "myTrades"]), 12)
        self.assertFalse(data["history_complete"])
        self.assertEqual(window.order_trade_checks(data)["matched"], 2)
        self.assertEqual(
            window.flows(data), {"BNB": "-0.2", "BTC": "2", "ETH": "1.9", "USDT": "-40.1"}
        )
        self.assertNotIn(b"123456", broker.canonical(data))

    def test_saturated_same_millisecond_and_total_page_budget_refuse(self):
        self.reader.trades = [trade("BTCUSDT", i, START) for i in range(2)]
        with (
            patch.object(window, "PAGE_LIMIT", 2),
            self.assertRaises(broker.Refused),
        ):
            self.capture()
        self.reader = Reader()
        with (
            patch.object(window, "PAGE_LIMIT", 2),
            patch.object(window, "MAX_PAGES", 1),
            self.assertRaises(broker.Refused),
        ):
            self.capture()

    def test_unscoped_orders_and_mismatching_covered_quantity_are_not_silent(self):
        self.reader.orders.append(order("SOLUSDT"))
        self.reader.orders[0]["executedQty"] = "1"
        self.reader.orders[1]["time"] = START - 1
        checks = window.order_trade_checks(self.capture())
        self.assertEqual(
            checks, {"matched": 0, "mismatched": 1, "outside_window": 1, "unscoped": 1}
        )

    def test_changing_account_and_duplicate_trade_identity_refused(self):
        self.reader.change_account = True
        with self.assertRaises(broker.Refused):
            self.capture()
        self.reader = Reader()
        self.reader.trades.append(trade("BTCUSDT", 10, END))
        with self.assertRaises(broker.Refused):
            self.capture()

    def test_offline_compare_distinguishes_same_scope_and_changed_trade(self):
        old = self.capture()
        current = copy.deepcopy(old)
        current["started_ms"] += 1000
        current["finished_ms"] += 1000
        report = window.compare(old, current, clock=lambda: NOW + 2000)
        self.assertTrue(report["scoped_evidence_matches"])
        self.assertTrue(report["covered_open_order_checks_pass"])
        self.assertTrue(report["all_open_orders_covered"])
        self.assertFalse(report["full_ledger_reconciled"])
        self.assertFalse(report["safe_to_submit"])
        current["trades"][0]["fee"] = "0.2"
        report = window.compare(old, current, clock=lambda: NOW + 2000)
        self.assertFalse(report["scoped_evidence_matches"])
        self.assertEqual(report["differences"]["trades"]["changed"], 1)
        with self.assertRaises(broker.Refused):
            window.compare(old, current, clock=lambda: NOW + 700_000)

    def test_evidence_requires_exact_external_digest_and_canonical_rows(self):
        data = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            digest = broker.publish(path, data)
            self.assertEqual(window.read_evidence(path, digest), data)
            with self.assertRaises(broker.Refused):
                window.read_evidence(path, "0" * 64)
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaises(broker.Refused):
                window.read_evidence(path, hashlib.sha256(path.read_bytes()).hexdigest())
        data["trades"].reverse()
        with self.assertRaises(broker.Refused):
            window.validate(data)

    def test_window_reader_rejects_linked_evidence_even_with_matching_digest(self):
        data = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            digest = broker.publish(path, data)
            alias = path.with_name("alias.json")
            os.link(path, alias)
            with self.assertRaises(broker.Refused):
                window.read_evidence(path, digest)
            alias.unlink()
            self.assertEqual(window.read_evidence(path, digest), data)

    def test_signed_window_and_all_orders_use_fixed_testnet_get_only(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"[]"

        class Opener:
            calls = []

            def open(self, request, timeout):
                self.calls.append(request)
                return Response()

        opener = Opener()
        reader = broker.TestnetReader("A" * 64, "B" * 64, opener=opener, clock=lambda: NOW)
        reader.get("myTrades", "BTCUSDT", 1000, start_ms=START, end_ms=END)
        reader.get("openOrders", all_symbols=True)
        for req in opener.calls:
            url = urlsplit(req.full_url)
            self.assertEqual(url.netloc, "testnet.binance.vision")
            self.assertEqual(req.get_method(), "GET")
            raw, signature = url.query.rsplit("&signature=", 1)
            self.assertEqual(
                signature, hmac.new(b"B" * 64, raw.encode(), hashlib.sha256).hexdigest()
            )
        self.assertEqual(
            parse_qs(urlsplit(opener.calls[0].full_url).query)["startTime"], [str(START)]
        )
        self.assertNotIn("symbol", parse_qs(urlsplit(opener.calls[1].full_url).query))
        for kwargs in (
            {"start_ms": START},
            {"start_ms": START, "end_ms": NOW},
            {"start_ms": 1, "end_ms": NOW - 1},
            {"all_symbols": True},
        ):
            with self.assertRaises(broker.Refused):
                reader.get("myTrades", "BTCUSDT", 1000, **kwargs)
        self.assertEqual(len(opener.calls), 2)

    def test_exact_atoms_do_not_depend_on_decimal_context(self):
        data = self.capture()
        data["trades"] = [
            {
                "symbol": "BTCUSDT",
                "qty": "0.000000000000000001",
                "quote_qty": "99999999999999999999999999999999.123456789012345678",
                "buyer": False,
                "fee": "0.000000000000000001",
                "fee_asset": "USDT",
            }
        ]
        self.assertEqual(
            window.flows(data),
            {
                "BTC": "-0.000000000000000001",
                "USDT": "99999999999999999999999999999999.123456789012345677",
            },
        )

    def test_capture_destination_is_checked_before_account_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "missing" / "out.json"
            with patch.object(broker, "TestnetReader") as reader, redirect_stderr(StringIO()):
                result = window.main(
                    [
                        "capture",
                        "--allow-testnet-readonly",
                        "--pair",
                        "BTC/USDT",
                        "--start-ms",
                        str(START),
                        "--end-ms",
                        str(END),
                        "--output",
                        str(path),
                    ]
                )
            self.assertEqual(result, 2)
            reader.assert_not_called()
            self.assertFalse(path.parent.exists())

    def test_pair_mapping_and_window_bounds_fail_before_private_reads(self):
        for pairs, start, end in (
            ([{"base": "BTC", "quote": "USDT", "symbol": "ETHUSDT"}], START, END),
            (PAIRS + PAIRS, START, END),
            (PAIRS, START, NOW),
            (PAIRS, 1, END),
        ):
            with self.assertRaises(broker.Refused):
                window.capture(self.reader, pairs, start, end)
        self.assertFalse(self.reader.calls)


if __name__ == "__main__":
    unittest.main()
