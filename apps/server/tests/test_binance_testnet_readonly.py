"""Mock-only Testnet signed GET and retained evidence comparison tests."""

import copy
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as probe
from tools import binance_testnet_submit as submit

NOW = 1_800_000_000_000
KEY = "A" * 64
SECRET = "B" * 64


def account():
    return {
        "accountType": "SPOT",
        "uid": 123456789,
        "updateTime": NOW - 1000,
        "canTrade": True,
        "canWithdraw": False,
        "canDeposit": True,
        "balances": [
            {"asset": "USDT", "free": "100.000", "locked": "2.5"},
            {"asset": "BTC", "free": "0.00000001", "locked": "0"},
            {"asset": "ETH", "free": "0.0", "locked": "0.0"},
        ],
    }


def orders():
    return [
        {
            "symbol": "BTCUSDT",
            "orderId": 15,
            "clientOrderId": "private-client-id",
            "side": "BUY",
            "type": "LIMIT",
            "status": "PARTIALLY_FILLED",
            "price": "20.00",
            "origQty": "2",
            "executedQty": "1",
            "cummulativeQuoteQty": "20",
            "stopPrice": "0",
            "icebergQty": "0",
            "time": NOW - 3000,
            "updateTime": NOW - 2000,
        }
    ]


def trades():
    return [
        {
            "symbol": "BTCUSDT",
            "id": 50,
            "orderId": 15,
            "price": "20",
            "qty": "1.0",
            "quoteQty": "20",
            "commission": "0.0001",
            "commissionAsset": "BTC",
            "time": NOW - 2000,
            "isBuyer": True,
            "isMaker": False,
        }
    ]


class Response:
    status = 200

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        return self.body[:size]


class Feed:
    def __init__(self):
        self.calls = []
        self.responses = {
            "time": {"serverTime": NOW},
            "account": account(),
            "openOrders": orders(),
            "myTrades": trades(),
        }
        self.change = None

    def open(self, request, timeout):
        self.calls.append(request)
        url = urlsplit(request.full_url)
        if url.netloc != "testnet.binance.vision" or request.get_method() != "GET":
            raise AssertionError("non-testnet read")
        route = url.path.rsplit("/", 1)[-1]
        value = copy.deepcopy(self.responses[route])
        if self.change:
            value = self.change(route, value)
        return Response(json.dumps(value).encode("utf-8"))


class ReadonlyTests(unittest.TestCase):
    def setUp(self):
        self.feed = Feed()
        self.reader = probe.TestnetReader(KEY, SECRET, opener=self.feed, clock=lambda: NOW)

    def capture(self):
        return probe.validate_snapshot(self.reader.capture("BTCUSDT", 10))

    def test_exact_signed_gets_and_private_field_filtering(self):
        snapshot = self.capture()
        self.assertEqual(len(self.feed.calls), 8)
        for request in self.feed.calls:
            url = urlsplit(request.full_url)
            self.assertEqual(url.scheme, "https")
            if url.path.endswith("/time"):
                self.assertFalse(url.query)
                self.assertIsNone(request.get_header("X-mbx-apikey"))
            else:
                query, signature = url.query.rsplit("&signature=", 1)
                expected = hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
                self.assertEqual(signature, expected)
                self.assertEqual(request.get_header("X-mbx-apikey"), KEY)
                self.assertEqual(parse_qs(query)["timestamp"], [str(NOW)])
                self.assertEqual(parse_qs(query)["recvWindow"], ["5000"])
        raw = probe.canonical(snapshot)
        for value in (KEY, SECRET, "123456789", "private-client-id"):
            self.assertNotIn(value.encode(), raw)
        self.assertEqual(snapshot["balances"][0]["free"], "0.00000001")
        self.assertEqual(snapshot["balances"][1]["free"], "100")
        self.assertFalse(snapshot["history_complete"])
        self.assertFalse(snapshot["safe_to_submit"])

    def test_refuses_non_get_route_and_clock_skew_before_private_request(self):
        for route in ("order", "sapi/v1/capital/withdraw/apply", "../account"):
            with self.assertRaises(probe.Refused):
                self.reader.get(route)
        self.assertFalse(self.feed.calls)
        self.feed.responses["time"]["serverTime"] += 5000
        with self.assertRaises(probe.Refused):
            self.capture()
        self.assertEqual(len(self.feed.calls), 1)

    def test_changed_account_or_orders_during_capture_refused(self):
        def change(route, value):
            if route == "account" and len(self.feed.calls) == 5:
                value["balances"][0]["free"] = "99"
            return value

        self.feed.change = change
        with self.assertRaises(probe.Refused):
            self.capture()

    def test_invalid_numeric_duplicate_and_wrong_symbol_rows_refused(self):
        for field, value in (("free", "NaN"), ("free", "-1"), ("free", 1.0)):
            self.feed.responses["account"] = account()
            self.feed.responses["account"]["balances"][0][field] = value
            with self.assertRaises(probe.Refused):
                self.capture()
        self.feed.responses["account"] = account()
        self.feed.responses["openOrders"] = orders() * 2
        with self.assertRaises(probe.Refused):
            self.capture()
        self.feed.responses["openOrders"] = orders()
        self.feed.responses["myTrades"][0]["symbol"] = "ETHUSDT"
        with self.assertRaises(probe.Refused):
            self.capture()

    def test_rate_limit_no_retry_and_no_secret_echo(self):
        class Limited:
            calls = 0

            def open(self, request, timeout):
                self.calls += 1
                raise HTTPError(request.full_url, 429, SECRET, {}, None)

        opener = Limited()
        reader = probe.TestnetReader(KEY, SECRET, opener=opener, clock=lambda: NOW)
        with self.assertRaises(probe.Refused) as caught:
            reader.get("account")
        self.assertEqual(str(caught.exception), "testnet_read_refused")
        self.assertEqual(opener.calls, 1)

    def test_scope_comparison_and_stale_wrong_identity_refusal(self):
        first = self.capture()
        second = copy.deepcopy(first)
        second["started_ms"] += 1000
        second["finished_ms"] += 1000
        report = probe.compare(first, second, clock=lambda: NOW + 2000)
        self.assertTrue(report["scope_matches"])
        self.assertFalse(report["safe_to_submit"])
        self.assertFalse(report["full_ledger_reconciled"])
        second["balances"][1]["free"] = "99"
        second["recent_trades"] = []
        report = probe.compare(first, second, clock=lambda: NOW + 2000)
        self.assertFalse(report["scope_matches"])
        self.assertEqual(report["differences"]["balances"]["changed"], 1)
        self.assertEqual(report["differences"]["recent_trades"]["missing"], 1)
        with self.assertRaises(probe.Refused):
            probe.compare(first, second, clock=lambda: NOW + 500_000)
        second["account_ref"] = "0" * 64
        with self.assertRaises(probe.Refused):
            probe.compare(first, second, clock=lambda: NOW + 2000)

    def test_exclusive_evidence_and_external_digest(self):
        snapshot = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshot.json"
            receipt = probe.publish(path, snapshot)
            self.assertEqual(probe.read_snapshot(path, receipt), snapshot)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(probe.Refused):
                probe.publish(path, snapshot)
            with self.assertRaises(probe.Refused):
                probe.read_snapshot(path, "0" * 64)
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaises(probe.Refused):
                probe.read_snapshot(path)

    def test_evidence_read_refuses_hardlink_symlink_and_special_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "snapshot.json"
            sha = probe.publish(path, self.capture())
            link = root / "link.json"
            link.symlink_to(path)
            with self.assertRaises(probe.Refused):
                probe.read_snapshot(link, sha)
            hardlink = root / "hardlink.json"
            os.link(path, hardlink)
            for member in (path, hardlink):
                with self.assertRaises(probe.Refused):
                    probe.read_snapshot(member, sha)
            hardlink.unlink()
            self.assertEqual(probe.read_snapshot(path, sha), self.capture())
            fifo = root / "fifo"
            os.mkfifo(fifo)
            with self.assertRaises(probe.Refused):
                probe.read_snapshot(fifo, sha)

    def test_read_refuses_replacement_with_same_bytes_after_path_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "snapshot.json"
            sha = probe.publish(path, self.capture())
            replacement = root / "replacement.json"
            replacement.write_bytes(path.read_bytes())
            real_open = os.open

            def replace_then_open(name, flags):
                replacement.replace(path)
                return real_open(name, flags)

            with (
                patch.object(probe.os, "open", side_effect=replace_then_open),
                self.assertRaisesRegex(probe.Refused, "snapshot_identity_changed"),
            ):
                probe.read_snapshot(path, sha)

    def test_cli_compare_requires_and_verifies_both_external_digests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.json"
            second = root / "second.json"
            snapshot = self.capture()
            first_sha = probe.publish(first, snapshot)
            current = copy.deepcopy(snapshot)
            current["started_ms"] += 1000
            current["finished_ms"] += 1000
            second_sha = probe.publish(second, current)
            args = [
                "compare",
                "--expected",
                str(first),
                "--expected-sha256",
                first_sha,
                "--observed",
                str(second),
            ]
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                probe.main(args)
            real_compare = probe.compare

            def fixed_clock(expected, observed, **kwargs):
                return real_compare(expected, observed, clock=lambda: NOW + 2000, **kwargs)

            stdout = StringIO()
            with (
                patch.object(probe, "compare", side_effect=fixed_clock),
                redirect_stdout(stdout),
            ):
                self.assertEqual(probe.main(args + ["--observed-sha256", second_sha]), 0)
            report = json.loads(stdout.getvalue())
            self.assertTrue(report["input_digests_verified"])
            self.assertEqual(report["expected_sha256"], first_sha)
            self.assertEqual(report["observed_sha256"], second_sha)
            self.assertFalse(report["safe_to_submit"])
            current["balances"][1]["free"] = "99"
            second.write_bytes(probe.canonical(current))
            with (
                patch.object(probe, "compare") as compare,
                redirect_stderr(StringIO()),
                redirect_stdout(StringIO()) as output,
            ):
                self.assertEqual(probe.main(args + ["--observed-sha256", second_sha]), 2)
            compare.assert_not_called()
            self.assertEqual(output.getvalue(), "")

    def test_invalid_capture_destination_refuses_before_reader_construction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            occupied = root / "occupied"
            occupied.write_text("keep")
            dangling = root / "dangling"
            dangling.symlink_to(root / "absent")
            for path in (occupied, dangling, root / "missing" / "out", occupied / "out"):
                with (
                    self.subTest(path=path),
                    patch.object(probe, "TestnetReader") as reader,
                    redirect_stderr(StringIO()),
                ):
                    result = probe.main(
                        [
                            "capture",
                            "--allow-testnet-readonly",
                            "--symbol",
                            "BTCUSDT",
                            "--output",
                            str(path),
                        ]
                    )
                    self.assertEqual(result, 2)
                    reader.assert_not_called()
            self.assertEqual(occupied.read_text(), "keep")
            self.assertTrue(dangling.is_symlink())
            self.assertFalse((root / "missing").exists())

    def test_cli_requires_opt_in_and_rejects_bad_snapshot(self):
        with self.assertRaises(SystemExit):
            probe.main(["capture", "--symbol", "BTCUSDT", "--output", "unused.json"])
        snapshot = self.capture()
        snapshot["safe_to_submit"] = True
        with self.assertRaises(probe.Refused):
            probe.validate_snapshot(snapshot)


class SubmitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = submit.OrderIntentJournal(self.root / "intent.sqlite")
        self.terms = submit.order_terms("BTC", "BUY", "2", "20", "40", "trial-001")
        self.account_ref = probe.normalize_account(account(), SECRET, NOW)["account_ref"]
        self.feed = Feed()
        self.feed.responses["openOrders"] = []
        self.posts = []
        self.fail_submit = False
        self.fail_test = False
        self.stop_after_test = False
        self.reader = probe.TestnetReader(KEY, SECRET, opener=self, clock=lambda: NOW)

    def open(self, request, timeout):
        if request.get_method() == "GET":
            return self.feed.open(request, timeout)
        self.assertEqual(request.get_method(), "POST")
        url = urlsplit(request.full_url)
        self.assertEqual(url.scheme, "https")
        self.assertEqual(url.netloc, "testnet.binance.vision")
        self.assertIn(url.path, ("/api/v3/order/test", "/api/v3/order"))
        self.assertEqual(url.query, "")
        query, signature = request.data.decode("ascii").rsplit("&signature=", 1)
        expected = hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(signature, expected)
        self.assertEqual(request.get_header("X-mbx-apikey"), KEY)
        params = parse_qs(query)
        self.assertEqual(params["symbol"], ["BTCUSDT"])
        self.assertEqual(params["timeInForce"], ["IOC"])
        self.assertEqual(params["newClientOrderId"], ["trial-001"])
        self.assertEqual(params["quantity"], ["2"])
        self.assertEqual(params["price"], ["20"])
        self.posts.append(url.path)
        if url.path.endswith("/test"):
            self.assertIsNone(self.journal.get("trial-001"))
            if self.fail_test:
                raise OSError("mock transport failure")
            if self.stop_after_test:
                (self.root / "intent.sqlite.STOP").touch()
            return Response(b"{}")
        self.assertEqual(self.journal.get("trial-001")["status"], "uncertain")
        self.assertTrue((self.root / "plan.json").is_file())
        if self.fail_submit:
            raise OSError("mock lost acknowledgment")
        return Response(
            json.dumps(
                {
                    "symbol": "BTCUSDT",
                    "clientOrderId": "trial-001",
                    "orderId": 99,
                    "transactTime": NOW,
                }
            ).encode("ascii")
        )

    def execute(self, **overrides):
        options = {
            "journal_path": self.journal.path,
            "expected_account_ref": self.account_ref,
            "plan_output": self.root / "plan.json",
            "ack_output": self.root / "ack.json",
            "allow_testnet_order": True,
        }
        options.update(overrides)
        return submit.submit(self.reader, self.terms, **options)

    def test_testnet_post_has_durable_intent_and_never_claims_fill(self):
        receipt = self.execute()
        self.assertEqual(self.posts, ["/api/v3/order/test", "/api/v3/order"])
        self.assertEqual(receipt["ack"]["order_id"], 99)
        self.assertFalse(receipt["fill_verified"])
        self.assertFalse(receipt["real_money"])
        self.assertFalse(receipt["safe_to_retry"])
        self.assertEqual(self.journal.get("trial-001")["status"], "uncertain")
        self.assertEqual(receipt, json.loads((self.root / "ack.json").read_text()))
        with self.assertRaises(probe.Refused):
            self.execute(
                plan_output=self.root / "another-plan.json",
                ack_output=self.root / "another-ack.json",
            )
        self.assertEqual(len(self.posts), 2)

    def test_lost_ack_is_never_retried(self):
        self.fail_submit = True
        with self.assertRaises(probe.Refused):
            self.execute()
        self.assertEqual(self.posts, ["/api/v3/order/test", "/api/v3/order"])
        self.assertEqual(self.journal.get("trial-001")["status"], "uncertain")
        self.assertFalse((self.root / "ack.json").exists())

    def test_failed_validation_and_stop_prevent_matching_post(self):
        self.fail_test = True
        with self.assertRaises(probe.Refused):
            self.execute()
        self.assertIsNone(self.journal.get("trial-001"))
        self.fail_test = False
        self.stop_after_test = True
        with self.assertRaises(probe.Refused):
            self.execute()
        self.assertEqual(self.posts, ["/api/v3/order/test"] * 2)
        self.assertIsNone(self.journal.get("trial-001"))

    def test_preflight_refuses_unapproved_and_wrong_account(self):
        with self.assertRaises(probe.Refused):
            self.execute(allow_testnet_order=False)
        self.assertEqual(self.feed.calls, [])
        with self.assertRaises(probe.Refused):
            self.execute(expected_account_ref="0" * 64)
        self.assertEqual(self.posts, [])
        self.assertIsNone(self.journal.get("trial-001"))

    def test_exact_notional_cap_and_invalid_order_inputs(self):
        with self.assertRaises(probe.Refused):
            submit.order_terms("BTC", "BUY", "2", "20.000000000000000001", "40", "trial-001")
        with self.assertRaises(probe.Refused):
            submit.order_terms("BTC", "BUY", "NaN", "20", "40", "trial-001")
        with self.assertRaises(probe.Refused):
            submit.order_terms("USDT", "BUY", "2", "20", "40", "trial-001")


if __name__ == "__main__":
    unittest.main()
