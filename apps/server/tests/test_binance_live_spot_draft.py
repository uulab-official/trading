"""Network-free production adapter checks; all credentials and replies are fixtures."""

import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker
from tools import binance_testnet_submit as order

NOW = 1_800_000_000_000
KEY = "A" * 64
SECRET = "B" * 64


class Response:
    status = 200

    def __init__(self, value):
        self.raw = json.dumps(value).encode("ascii")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit):
        return self.raw[:limit]


class LiveDraftTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.journal = order.OrderIntentJournal(self.root / "intent.sqlite")
        self.client = live.LiveSpotClient(KEY, SECRET, opener=self, clock=lambda: NOW)
        self.account_ref = hmac.new(
            SECRET.encode("ascii"), b"live-spot-account-v1:123", hashlib.sha256
        ).hexdigest()
        self.terms = order.order_terms("BTC", "BUY", "1", "20", "20", "fixture-001")
        self.routes = []
        self.flags = dict(live.PERMISSIONS)
        self.lost_ack = False
        self.stopped = False

    def open(self, request, timeout):
        self.assertEqual(timeout, 10)
        url = urlsplit(request.full_url)
        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.netloc, "api.binance.com")
        route = request.get_method(), url.path
        self.assertIn(route, live.ROUTES)
        self.routes.append(route)
        if url.path == "/api/v3/time":
            self.assertEqual(url.query, "")
            return Response({"serverTime": NOW})
        query = url.query if route[0] == "GET" else request.data.decode("ascii")
        unsigned, signature = query.rsplit("&signature=", 1)
        self.assertEqual(
            signature, hmac.new(SECRET.encode(), unsigned.encode(), hashlib.sha256).hexdigest()
        )
        self.assertEqual(request.get_header("X-mbx-apikey"), KEY)
        params = parse_qs(unsigned)
        self.assertEqual(params["timestamp"], [str(NOW)])
        if url.path == "/sapi/v1/account/apiRestrictions":
            return Response(self.flags)
        if url.path == "/api/v3/account":
            return Response(
                {
                    "accountType": "SPOT",
                    "uid": 123,
                    "updateTime": NOW,
                    "canTrade": True,
                    "canWithdraw": False,
                    "canDeposit": True,
                    "balances": [{"asset": "USDT", "free": "100", "locked": "0"}],
                }
            )
        if url.path == "/api/v3/openOrders":
            return Response([])
        if route[0] == "POST":
            self.assertEqual(params["newClientOrderId"], ["fixture-001"])
            self.assertEqual(params["timeInForce"], ["IOC"])
            self.assertEqual(params["quantity"], ["1"])
            self.assertEqual(params["price"], ["20"])
            if url.path.endswith("/test"):
                if self.stopped:
                    (self.root / "intent.sqlite.STOP").touch()
                return Response({})
            self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")
            if self.lost_ack:
                raise OSError("fixture timeout")
            return Response(
                {
                    "symbol": "BTCUSDT",
                    "clientOrderId": "fixture-001",
                    "orderId": 17,
                    "transactTime": NOW,
                }
            )
        self.assertEqual(params["origClientOrderId"], ["fixture-001"])
        return Response(
            {
                "symbol": "BTCUSDT",
                "clientOrderId": "fixture-001",
                "orderId": 17,
                "side": "BUY",
                "type": "LIMIT",
                "timeInForce": "IOC",
                "price": "20",
                "origQty": "1",
                "executedQty": "0.5",
                "cummulativeQuoteQty": "10",
                "status": "EXPIRED",
            }
        )

    def prepare(self):
        return live.prepare(self.client, self.terms, self.account_ref, self.root / "plan.json")

    def execute(self, digest, confirm=lambda *_: True):
        return live.execute_once(
            self.client,
            plan_path=self.root / "plan.json",
            plan_sha256=digest,
            journal_path=self.journal.path,
            ack_output=self.root / "ack.json",
            confirm=confirm,
        )

    def count_orders(self):
        return self.routes.count(("POST", "/api/v3/order"))

    def test_prepare_only_validates_and_requires_exact_manual_approval(self):
        plan, digest = self.prepare()
        self.assertFalse(plan["matching_order_sent"])
        self.assertEqual(self.count_orders(), 0)
        with self.assertRaises(broker.Refused):
            self.execute(digest, confirm=lambda *_: False)
        self.assertEqual(self.count_orders(), 0)
        self.assertIsNone(self.journal.get("fixture-001"))

    def test_approved_mock_submission_is_durable_and_does_not_claim_fill(self):
        _, digest = self.prepare()
        result = self.execute(digest)
        self.assertTrue(result["real_money_order_acknowledged"])
        self.assertFalse(result["fill_verified"])
        self.assertEqual(self.count_orders(), 1)
        self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        self.assertEqual(self.count_orders(), 1)

    def test_lost_ack_requires_lookup_and_never_retries(self):
        _, digest = self.prepare()
        self.lost_ack = True
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        self.assertEqual(self.count_orders(), 1)
        self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")
        self.assertFalse((self.root / "ack.json").exists())
        observed = self.client.query_order(self.terms)
        self.assertEqual(observed["status"], "EXPIRED")
        self.assertEqual(observed["filled_qty"], "0.5")
        self.assertFalse(observed["full_ledger_reconciled"])
        self.assertEqual(self.count_orders(), 1)

    def test_permission_withdrawal_and_stop_block_order(self):
        self.flags["enableWithdrawals"] = True
        with self.assertRaises(broker.Refused):
            self.prepare()
        self.assertEqual(self.count_orders(), 0)
        self.flags["enableWithdrawals"] = False
        _, digest = self.prepare()
        self.stopped = True
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        self.assertEqual(self.count_orders(), 0)

    def test_changed_plan_and_expired_plan_block_order(self):
        _, digest = self.prepare()
        path = self.root / "plan.json"
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        path.write_bytes(raw)
        self.client.clock = lambda: NOW + live.MAX_PLAN_AGE_MS + 1
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        self.assertEqual(self.count_orders(), 0)


if __name__ == "__main__":
    unittest.main()
