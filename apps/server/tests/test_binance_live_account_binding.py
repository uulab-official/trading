"""Network-free tests of local cross-key identity checks."""

import copy
import hashlib
import hmac
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_account_binding as binding
from tools import binance_live_risk_snapshot as snapshot
from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker

NOW = 1_800_000_000_000
MANIFEST = "a" * 64
CAPTURE = "b" * 64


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


class Transport:
    def __init__(self, key, secret, permissions):
        self.key = key
        self.secret = secret
        self.permissions = dict(permissions)
        self.uid = 123
        self.calls = []
        self.account_reads = 0
        self.open_orders = []
        self.change_balance = False

    def reference(self):
        message = f"live-spot-account-v1:{self.uid}".encode("ascii")
        return hmac.new(self.secret.encode("ascii"), message, hashlib.sha256).hexdigest()

    def open(self, request, timeout):
        assert request.get_method() == "GET"
        assert timeout == 10
        url = urlsplit(request.full_url)
        assert url.scheme == "https" and url.netloc == "api.binance.com"
        self.calls.append(url.path)
        if url.path == "/api/v3/time":
            assert url.query == ""
            return Response({"serverTime": NOW})
        unsigned, signature = url.query.rsplit("&signature=", 1)
        assert (
            signature
            == hmac.new(self.secret.encode(), unsigned.encode(), hashlib.sha256).hexdigest()
        )
        assert request.get_header("X-mbx-apikey") == self.key
        if url.path == "/sapi/v1/account/apiRestrictions":
            return Response(self.permissions)
        if url.path == "/api/v3/openOrders":
            return Response(self.open_orders)
        if url.path == "/api/v3/account":
            self.account_reads += 1
            free = "99" if self.change_balance and self.account_reads == 2 else "100"
            return Response(
                {
                    "accountType": "SPOT",
                    "uid": self.uid,
                    "updateTime": NOW,
                    "canTrade": True,
                    "canWithdraw": False,
                    "canDeposit": True,
                    "balances": [{"asset": "USDT", "free": free, "locked": "0"}],
                }
            )
        raise AssertionError("unexpected route")


class AccountBindingTests(unittest.TestCase):
    def setUp(self):
        self.trade = Transport("A" * 64, "B" * 64, live.PERMISSIONS)
        self.read = Transport("C" * 64, "D" * 64, snapshot.READONLY_PERMISSIONS)
        self.trade_client = live.ReadOnlyEvidenceClient(
            self.trade.key, self.trade.secret, opener=self.trade, clock=lambda: NOW
        )
        self.read_client = snapshot.ReadOnlyClient(
            self.read.key, self.read.secret, opener=self.read, clock=lambda: NOW
        )
        self.ledger = {
            "mode": "offline_spot_fifo_review",
            "manifest_sha256": MANIFEST,
            "account_ref": self.trade.reference(),
            "safe_to_submit": False,
            "balance_chain_matches": True,
        }
        self.capture = {
            "mode": "draft_live_readonly_risk_capture",
            "state": {"account_ref": self.read.reference()},
            "safe_to_submit": False,
        }

    def review(self):
        return binding.review_binding(
            self.trade_client,
            self.read_client,
            self.ledger,
            self.capture,
            manifest_sha=MANIFEST,
            capture_sha=CAPTURE,
        )

    def test_two_consistent_reads_emit_existing_assertion_without_secrets_or_uid(self):
        result = self.review()
        self.assertEqual(
            result,
            {
                "version": 1,
                "mode": "operator_asserted_spot_account_binding",
                "fifo_account_ref": self.trade.reference(),
                "readonly_account_ref": self.read.reference(),
                "manifest_sha256": MANIFEST,
                "capture_sha256": CAPTURE,
            },
        )
        self.assertEqual(self.trade.account_reads, 2)
        self.assertEqual(self.read.account_reads, 2)
        raw = broker.canonical(result)
        self.assertNotIn(self.trade.secret.encode(), raw)
        self.assertNotIn(self.read.secret.encode(), raw)
        self.assertNotIn(b'"uid"', raw)

    def test_distinct_exchange_accounts_are_refused_even_with_matching_balances(self):
        self.read.uid = 456
        self.capture["state"]["account_ref"] = self.read.reference()
        with self.assertRaisesRegex(broker.Refused, "binding_exchange_uid_mismatch"):
            self.review()

    def test_retained_reference_and_permissions_must_match(self):
        self.capture["state"]["account_ref"] = "0" * 64
        with self.assertRaisesRegex(broker.Refused, "binding_reference_mismatch"):
            self.review()
        self.capture["state"]["account_ref"] = self.read.reference()
        self.read.permissions["enableSpotAndMarginTrading"] = True
        with self.assertRaisesRegex(broker.Refused, "binding_key_permissions"):
            self.review()

    def test_balance_change_and_open_orders_refuse_binding(self):
        self.trade.change_balance = True
        with self.assertRaisesRegex(broker.Refused, "binding_account_changed"):
            self.review()
        self.trade.change_balance = False
        self.read.open_orders = [{"symbol": "BTCUSDT"}]
        with self.assertRaisesRegex(broker.Refused, "binding_open_orders"):
            self.review()

    def test_rejects_mutating_client_same_credentials_and_unsafe_retained_inputs(self):
        original = self.trade_client
        self.trade_client = live.LiveSpotClient(
            self.trade.key, self.trade.secret, opener=self.trade, clock=lambda: NOW
        )
        with self.assertRaisesRegex(broker.Refused, "readonly_transport_required"):
            self.review()
        self.trade_client = original
        saved = self.read_client
        self.read_client = snapshot.ReadOnlyClient(
            self.trade.key, self.trade.secret, opener=self.trade, clock=lambda: NOW
        )
        with self.assertRaisesRegex(broker.Refused, "distinct_keys_required"):
            self.review()
        self.read_client = saved
        self.ledger = copy.deepcopy(self.ledger)
        self.ledger["safe_to_submit"] = True
        with self.assertRaisesRegex(broker.Refused, "invalid_retained_inputs"):
            self.review()
        self.assertEqual(self.trade.calls, [])
        self.assertEqual(self.read.calls, [])


if __name__ == "__main__":
    unittest.main()
