"""Terminal-order observation checks using synthetic signed GET responses."""

import copy
import hashlib
import hmac
import json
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

from tools import binance_testnet_order_evidence as terminal
from tools import binance_testnet_readonly as broker

NOW = 1_800_000_000_000
KEY = "A" * 64
SECRET = "B" * 64
LOOKUP = {"symbol": "BTCUSDT", "order_id": 7}


def order():
    return {
        "symbol": "BTCUSDT",
        "orderId": 7,
        "status": "CANCELED",
        "side": "BUY",
        "type": "LIMIT",
        "origQty": "2",
        "executedQty": "1",
        "cummulativeQuoteQty": "10",
        "origQuoteOrderQty": "0",
        "price": "10",
        "stopPrice": "0",
        "icebergQty": "0",
        "time": NOW - 20_000,
        "updateTime": NOW - 10_000,
        "clientOrderId": "private-client-order-id",
    }


class Response:
    status = 200

    def __init__(self, value):
        self.raw = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size):
        return self.raw[:size]


class Feed:
    def __init__(self):
        self.calls = []
        self.value = order()
        self.changed = None

    def open(self, request, timeout):
        self.calls.append(request)
        url = urlsplit(request.full_url)
        assert url.netloc == "testnet.binance.vision"
        assert request.get_method() == "GET"
        if url.path == "/api/v3/time":
            return Response({"serverTime": NOW})
        if url.path == "/api/v3/account":
            return Response(
                {
                    "accountType": "SPOT",
                    "uid": 123456789,
                    "updateTime": NOW - 5000,
                    "canTrade": True,
                    "canWithdraw": False,
                    "canDeposit": True,
                    "balances": [],
                }
            )
        assert url.path == "/api/v3/order"
        value = copy.deepcopy(self.value)
        if self.changed and len(self.calls) > 3:
            value.update(self.changed)
        return Response(value)


class TerminalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.feed = Feed()
        self.reader = broker.TestnetReader(KEY, SECRET, opener=self.feed, clock=lambda: NOW)

    def capture(self):
        return terminal.capture(self.reader, [LOOKUP])

    def test_two_equal_reads_and_fixed_signed_get(self):
        data = self.capture()
        self.assertEqual(len(self.feed.calls), 6)
        orders = [req for req in self.feed.calls if req.full_url.split("?")[0].endswith("/order")]
        self.assertEqual(len(orders), 2)
        for request in orders:
            query, signature = urlsplit(request.full_url).query.rsplit("&signature=", 1)
            self.assertEqual(
                signature, hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
            )
            self.assertEqual(
                parse_qs(query),
                {
                    "symbol": ["BTCUSDT"],
                    "orderId": ["7"],
                    "recvWindow": ["5000"],
                    "timestamp": [str(NOW)],
                },
            )
        self.assertEqual(data["orders"][0]["status"], "CANCELED")
        self.assertFalse(data["safe_to_submit"])
        raw = broker.canonical(data)
        for forbidden in (KEY, SECRET, "123456789", "private-client-order-id"):
            self.assertNotIn(forbidden.encode(), raw)

    def test_bad_scope_and_generic_order_route_fail_without_request(self):
        for lookups in ([], [LOOKUP, LOOKUP], [{"symbol": "BTCUSDT", "order_id": True}]):
            with self.assertRaises(broker.Refused):
                terminal.capture(self.reader, lookups)
        with self.assertRaises(broker.Refused):
            self.reader.get("order")
        with self.assertRaises(broker.Refused):
            self.reader.query_order("BTCUSDT", -1)
        self.assertEqual(self.feed.calls, [])

    def test_nonterminal_unknown_or_inconsistent_response_refused(self):
        for changes in (
            {"status": "NEW", "executedQty": "0", "cummulativeQuoteQty": "0"},
            {"orderId": 8},
            {"status": "FILLED"},
            {"cummulativeQuoteQty": "-1"},
            {"origQuoteOrderQty": "10"},
            {"status": "REJECTED"},
        ):
            with self.subTest(changes=changes), self.assertRaises(broker.Refused):
                self.feed.value = {**order(), **changes}
                self.capture()
        self.feed.value = {
            **order(),
            "status": "FILLED",
            "executedQty": "2",
            "cummulativeQuoteQty": "20",
        }
        self.assertEqual(self.capture()["orders"][0]["status"], "FILLED")

    def test_changed_observation_refused_and_pinned_file_required(self):
        self.feed.changed = {"updateTime": NOW - 9000}
        with self.assertRaises(broker.Refused):
            self.capture()
        self.feed.changed = None
        data = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "terminal.json"
            sha = broker.publish(path, data)
            self.assertEqual(terminal.read_evidence(path, sha), data)
            with self.assertRaises(broker.Refused):
                terminal.read_evidence(path, "0" * 64)
            data["orders"][0]["status"] = "NEW"
            with self.assertRaises(broker.Refused):
                terminal.validate(data)

    def test_cli_invalid_destination_refuses_before_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing" / "out.json"
            with (
                patch.object(broker, "TestnetReader") as reader,
                redirect_stderr(StringIO()),
            ):
                result = terminal.main(
                    ["--allow-testnet-readonly", "--order", "BTCUSDT:7", "--output", str(path)]
                )
            self.assertEqual(result, 2)
            reader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
