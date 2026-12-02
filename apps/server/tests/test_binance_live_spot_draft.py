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
from tools import binance_live_spot_evidence as evidence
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
        self.trade_rows = [
            {
                "symbol": "BTCUSDT",
                "id": 31,
                "orderId": 17,
                "price": "20",
                "qty": "0.3",
                "quoteQty": "6",
                "commission": "0.0003",
                "commissionAsset": "BTC",
                "time": NOW,
                "isBuyer": True,
                "isMaker": False,
            },
            {
                "symbol": "BTCUSDT",
                "id": 32,
                "orderId": 17,
                "price": "20",
                "qty": "0.2",
                "quoteQty": "4",
                "commission": "0.004",
                "commissionAsset": "USDT",
                "time": NOW,
                "isBuyer": True,
                "isMaker": False,
            },
        ]
        self.order_status = "EXPIRED"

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
        if url.path == "/api/v3/myTrades":
            self.assertEqual(params["symbol"], ["BTCUSDT"])
            self.assertEqual(params["orderId"], ["17"])
            self.assertEqual(params["limit"], ["1000"])
            return Response(self.trade_rows)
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
                "status": self.order_status,
                "time": NOW,
                "updateTime": NOW,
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

    def capture_evidence(self, digest, include_ack=True):
        options = {}
        if include_ack:
            path = self.root / "ack.json"
            options.update(ack_path=path, ack_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        return evidence.capture(
            self.client,
            plan_path=self.root / "plan.json",
            plan_sha256=digest,
            journal_path=self.journal.path,
            **options,
        )

    def test_terminal_partial_fill_and_fees_are_exact_and_read_only(self):
        _, digest = self.prepare()
        self.execute(digest)
        result = self.capture_evidence(digest)
        self.assertEqual(result["trade_count"], 2)
        self.assertTrue(result["ack_correlated"])
        self.assertTrue(result["order_trade_totals_match"])
        self.assertEqual(
            result["totals"],
            {
                "filled_quantity": "0.5",
                "gross_quote": "10",
                "fees_by_asset": {"BTC": "0.0003", "USDT": "0.004"},
                "net_asset_deltas": {"BTC": "0.4997", "USDT": "-10.004"},
            },
        )
        self.assertFalse(result["full_ledger_reconciled"])
        self.assertFalse(result["safe_to_submit"])
        self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")
        self.assertEqual(self.count_orders(), 1)
        self.assertEqual(self.routes.count(("GET", "/api/v3/myTrades")), 2)

    def test_terminal_evidence_can_recover_lost_ack_without_retransmission(self):
        _, digest = self.prepare()
        self.lost_ack = True
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        result = self.capture_evidence(digest, include_ack=False)
        self.assertFalse(result["ack_correlated"])
        self.assertEqual(result["totals"]["gross_quote"], "10")
        self.assertEqual(self.count_orders(), 1)
        self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")

    def test_incomplete_or_duplicate_trade_evidence_is_refused(self):
        _, digest = self.prepare()
        self.execute(digest)
        rows = self.trade_rows[:]
        self.trade_rows = rows[:1]
        with self.assertRaisesRegex(broker.Refused, "trade_totals_do_not_match_order"):
            self.capture_evidence(digest)
        self.trade_rows = [rows[0], rows[0]]
        with self.assertRaisesRegex(broker.Refused, "duplicate_identity"):
            self.capture_evidence(digest)
        self.trade_rows = rows
        self.trade_rows[1]["orderId"] = 18
        with self.assertRaisesRegex(broker.Refused, "trade_order_mismatch"):
            self.capture_evidence(digest)
        self.assertEqual(self.count_orders(), 1)

    def test_nonterminal_and_wrong_side_or_price_evidence_is_refused(self):
        _, digest = self.prepare()
        self.execute(digest)
        self.order_status = "PARTIALLY_FILLED"
        with self.assertRaisesRegex(broker.Refused, "order_not_terminal"):
            self.capture_evidence(digest)
        self.order_status = "EXPIRED"
        self.trade_rows[0]["isBuyer"] = False
        with self.assertRaisesRegex(broker.Refused, "trade_side_mismatch"):
            self.capture_evidence(digest)
        self.trade_rows[0]["isBuyer"] = True
        self.trade_rows[0]["price"] = "21"
        with self.assertRaisesRegex(broker.Refused, "fill_price_outside_limit"):
            self.capture_evidence(digest)
        self.assertEqual(self.count_orders(), 1)

    def test_order_evidence_requires_existing_uncertain_intent(self):
        _, digest = self.prepare()
        with self.assertRaisesRegex(broker.Refused, "unmatched_or_missing_order_intent"):
            self.capture_evidence(digest, include_ack=False)
        self.assertEqual(self.count_orders(), 0)
        self.assertEqual(self.routes.count(("GET", "/api/v3/myTrades")), 0)

    def test_decimal_movements_remain_exact(self):
        from fractions import Fraction

        self.assertEqual(
            evidence.decimal_text(Fraction("0.000000000000000001")), "0.000000000000000001"
        )
        self.assertEqual(
            evidence.decimal_text(Fraction("-10000000000000000000.01")), "-10000000000000000000.01"
        )
        with self.assertRaises(broker.Refused):
            evidence.decimal_text(Fraction(1, 3))


if __name__ == "__main__":
    unittest.main()
