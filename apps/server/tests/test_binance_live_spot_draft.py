"""Network-free production adapter checks; all credentials and replies are fixtures."""

import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_fifo_review as fifo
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
        self.state_dir = self.root / "account-state"
        self.state_dir.mkdir(mode=0o700)
        self.journal = order.OrderIntentJournal(self.root / "intent.sqlite")
        self.clock_ms = NOW
        self.account_balances = [{"asset": "USDT", "free": "100", "locked": "0"}]
        self.client = live.LiveSpotClient(KEY, SECRET, opener=self, clock=lambda: self.clock_ms)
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
            return Response({"serverTime": self.clock_ms})
        query = url.query if route[0] == "GET" else request.data.decode("ascii")
        unsigned, signature = query.rsplit("&signature=", 1)
        self.assertEqual(
            signature, hmac.new(SECRET.encode(), unsigned.encode(), hashlib.sha256).hexdigest()
        )
        self.assertEqual(request.get_header("X-mbx-apikey"), KEY)
        params = parse_qs(unsigned)
        self.assertEqual(params["timestamp"], [str(self.clock_ms)])
        if url.path == "/sapi/v1/account/apiRestrictions":
            return Response(self.flags)
        if url.path == "/api/v3/account":
            return Response(
                {
                    "accountType": "SPOT",
                    "uid": 123,
                    "updateTime": self.clock_ms,
                    "canTrade": True,
                    "canWithdraw": False,
                    "canDeposit": True,
                    "balances": self.account_balances,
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
            self.assertTrue(live.attempt_guard_path(self.state_dir, self.account_ref).is_file())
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
            state_dir=self.state_dir,
            ack_output=self.root / "ack.json",
            confirm=confirm,
        )

    def count_orders(self):
        return self.routes.count(("POST", "/api/v3/order"))

    def evidence_client(self):
        return live.ReadOnlyEvidenceClient(KEY, SECRET, opener=self, clock=lambda: self.clock_ms)

    def test_recovery_transport_refuses_all_mutating_routes(self):
        client = self.evidence_client()
        for method, route in (
            ("POST", "/api/v3/order"),
            ("POST", "/api/v3/order/test"),
            ("DELETE", "/api/v3/order"),
            ("PUT", "/api/v3/order"),
        ):
            with self.subTest(method=method, route=route):
                with self.assertRaisesRegex(broker.Refused, "readonly_evidence_route_refused"):
                    client._request(method, route)
        with self.assertRaisesRegex(broker.Refused, "readonly_evidence_route_refused"):
            client.validate_order(self.terms)
        with self.assertRaisesRegex(broker.Refused, "readonly_evidence_route_refused"):
            client._submit_once(self.terms)
        self.assertEqual(self.routes, [])

    def test_recovery_transport_preserves_account_identity_and_reads_terminal_evidence(self):
        digest, path, baseline_sha = self.setup_balance_comparison()
        before = len(self.routes)
        self.client = self.evidence_client()
        result = self.capture_evidence(digest, baseline_path=path, baseline_sha256=baseline_sha)
        self.assertEqual(result["account_ref"], self.account_ref)
        self.assertTrue(result["balance_comparison"]["observed_balance_deltas_match"])
        self.assertTrue(all(method == "GET" for method, _ in self.routes[before:]))
        self.assertEqual(self.count_orders(), 1)

    def test_permission_schema_refuses_missing_or_unknown_fields(self):
        for field, value, reason in (
            ("enableFixReadOnly", True, "unsafe_or_unverified_key_permissions"),
            ("enableFutureUnknownCapability", True, "unknown_key_permission_field"),
            ("enableFutureUnknownCapability", False, "unknown_key_permission_field"),
        ):
            self.flags = dict(live.PERMISSIONS)
            self.flags[field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(broker.Refused, reason):
                    self.prepare()
        self.flags = dict(live.PERMISSIONS)
        del self.flags["enableFixReadOnly"]
        with self.assertRaisesRegex(broker.Refused, "missing_key_permissions"):
            self.prepare()
        self.flags = {
            **live.PERMISSIONS,
            "createTime": NOW - 1000,
            "tradingAuthorityExpirationTime": NOW + 1000,
        }
        self.prepare()
        self.assertEqual(self.count_orders(), 0)

    def test_guard_survives_lost_ack_and_blocks_other_journal(self):
        _, digest = self.prepare()
        self.lost_ack = True
        with self.assertRaises(broker.Refused):
            self.execute(digest)
        guard = live.attempt_guard_path(self.state_dir, self.account_ref)
        record = broker.decode(guard.read_bytes())
        self.assertEqual(record["plan_sha256"], digest)
        self.assertEqual(record["client_id"], self.terms["client_id"])
        self.assertFalse(record["matching_order_outcome_known"])
        self.assertFalse(record["safe_to_retry"])
        self.assertEqual(guard.stat().st_mode & 0o777, 0o600)
        other = order.OrderIntentJournal(self.root / "other.sqlite")
        with self.assertRaisesRegex(broker.Refused, "account_attempt_already_recorded"):
            live.execute_once(
                self.client,
                plan_path=self.root / "plan.json",
                plan_sha256=digest,
                journal_path=other.path,
                state_dir=self.state_dir,
                ack_output=self.root / "another-ack.json",
                confirm=lambda *_: True,
            )
        self.assertEqual(other.audit_integrity()["intent_count"], 0)
        self.assertEqual(self.count_orders(), 1)

    def test_concurrent_approved_plans_share_one_durable_attempt_slot(self):
        plan, digest = self.prepare()
        second = {
            **plan,
            "terms": order.order_terms("BTC", "BUY", "1", "20", "20", "fixture-002"),
        }
        other_path = self.root / "second-plan.json"
        other_digest = broker.publish(other_path, second)
        other = order.OrderIntentJournal(self.root / "second.sqlite")
        barrier = Barrier(2)
        calls = []
        guard = live.attempt_guard_path(self.state_dir, self.account_ref)

        class FixtureClient:
            def clock(self):
                return NOW

            def preflight(self, terms, account_ref):
                return NOW

            def validate_order(self, terms):
                pass

            def check_clock(self):
                return NOW

            def _submit_once(self, terms):
                calls.append(terms["client_id"])
                if not guard.is_file():
                    raise AssertionError("missing durable attempt guard")
                return {
                    "symbol": terms["symbol"],
                    "client_id": terms["client_id"],
                    "order_id": 17,
                    "transaction_ms": NOW,
                }

        def confirm(*_):
            barrier.wait(timeout=5)
            return True

        def attempt(plan_path, sha, journal_path, ack_path):
            try:
                live.execute_once(
                    FixtureClient(),
                    plan_path=plan_path,
                    plan_sha256=sha,
                    journal_path=journal_path,
                    state_dir=self.state_dir,
                    ack_output=ack_path,
                    confirm=confirm,
                )
            except (broker.Refused, FileExistsError):
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                attempt,
                self.root / "plan.json",
                digest,
                self.journal.path,
                self.root / "ack.json",
            )
            second = pool.submit(
                attempt, other_path, other_digest, other.path, self.root / "second-ack.json"
            )
            self.assertEqual(sorted([first.result(), second.result()]), [False, True])
        self.assertEqual(len(calls), 1)
        self.assertEqual(broker.decode(guard.read_bytes())["client_id"], calls[0])
        self.assertEqual(
            self.journal.audit_integrity()["intent_count"]
            + other.audit_integrity()["intent_count"],
            1,
        )

    def test_guard_requires_private_directory_and_strict_plan_schema(self):
        _, digest = self.prepare()
        self.state_dir.chmod(0o755)
        with self.assertRaisesRegex(broker.Refused, "live_state_directory_not_private"):
            self.execute(digest)
        self.state_dir.chmod(0o700)
        path = self.root / "plan.json"
        value = broker.decode(path.read_bytes())
        value["unexpected"] = True
        alternate = self.root / "alternate.json"
        sha = broker.publish(alternate, value)
        with self.assertRaisesRegex(broker.Refused, "invalid_live_plan_schema"):
            live.read_plan(alternate, sha)
        self.assertEqual(self.count_orders(), 0)
        self.assertFalse(live.attempt_guard_path(self.state_dir, self.account_ref).exists())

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

    def capture_evidence(self, digest, include_ack=True, **options):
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

    def capture_preorder(self, digest):
        value = balance.capture_baseline(
            self.client,
            plan_path=self.root / "plan.json",
            plan_sha256=digest,
            journal_path=self.journal.path,
        )
        path = self.root / "baseline.json"
        return path, broker.publish(path, value)

    def setup_balance_comparison(self):
        self.clock_ms = NOW - 3000
        _, digest = self.prepare()
        path, baseline_sha = self.capture_preorder(digest)
        self.clock_ms = NOW
        self.execute(digest)
        self.account_balances = [
            {"asset": "BTC", "free": "0.4997", "locked": "0"},
            {"asset": "USDT", "free": "89.996", "locked": "0"},
        ]
        return digest, path, baseline_sha

    def test_exact_pre_post_balance_match_without_approval(self):
        digest, path, baseline_sha = self.setup_balance_comparison()
        result = self.capture_evidence(digest, baseline_path=path, baseline_sha256=baseline_sha)
        report = result["balance_comparison"]
        self.assertTrue(report["observed_balance_deltas_match"])
        self.assertFalse(report["other_account_activity_excluded"])
        self.assertFalse(result["full_ledger_reconciled"])
        self.assertFalse(result["safe_to_submit"])
        self.assertEqual([row["difference"] for row in report["rows"]], ["0", "0"])
        self.assertEqual(self.journal.get("fixture-001")["status"], "uncertain")
        self.assertEqual(self.count_orders(), 1)

    def test_captured_v2_evidence_replays_with_pinned_ack_and_baseline(self):
        digest, path, baseline_sha = self.setup_balance_comparison()
        result = self.capture_evidence(digest, baseline_path=path, baseline_sha256=baseline_sha)
        self.assertEqual(result["version"], 2)
        plan = live.read_plan(self.root / "plan.json", digest)
        baseline = balance.read_baseline(path, baseline_sha, plan, digest)
        ack_path = self.root / "ack.json"
        ack_sha = hashlib.sha256(ack_path.read_bytes()).hexdigest()
        ack = evidence.read_ack(ack_path, ack_sha, plan, digest)
        reviewed = fifo.audit_order(
            result,
            plan,
            baseline,
            plan_sha=digest,
            baseline_sha=baseline_sha,
            ack=ack,
            ack_sha=ack_sha,
        )
        report = fifo.replay([reviewed], self.account_ref)
        self.assertTrue(report["all_ack_files_correlated"])
        self.assertEqual(report["ending_cash_usdt"]["display"], "89.996")
        self.assertEqual(report["remaining_cost_usdt"]["display"], "10.004")
        self.assertFalse(report["actual_realized_profit_verified"])
        self.assertEqual(self.count_orders(), 1)

    def test_unrelated_balance_change_is_detected(self):
        digest, path, baseline_sha = self.setup_balance_comparison()
        self.account_balances.append({"asset": "BNB", "free": "1", "locked": "0"})
        result = self.capture_evidence(digest, baseline_path=path, baseline_sha256=baseline_sha)
        report = result["balance_comparison"]
        self.assertFalse(report["observed_balance_deltas_match"])
        row = next(item for item in report["rows"] if item["asset"] == "BNB")
        self.assertEqual(row["difference"], "1")
        self.assertFalse(result["safe_to_submit"])

    def test_preorder_baseline_digest_and_timing_required(self):
        digest, path, baseline_sha = self.setup_balance_comparison()
        with self.assertRaises(broker.Refused):
            self.capture_evidence(digest, baseline_path=path, baseline_sha256="0" * 64)
        data = broker.decode(path.read_bytes())
        data["finished_ms"] = NOW
        plan = live.read_plan(self.root / "plan.json", digest)
        checked = balance.validate_baseline(data, plan, digest)
        with self.assertRaisesRegex(broker.Refused, "baseline_not_strictly_before_order"):
            balance.compare(
                checked,
                self.client.account(),
                self.client.query_order(self.terms),
                {"BTC": "0.4997", "USDT": "-10.004"},
                observed_ms=NOW,
            )
        self.assertEqual(self.count_orders(), 1)

    def test_baseline_cannot_be_created_after_submission(self):
        _, digest = self.prepare()
        self.execute(digest)
        with self.assertRaisesRegex(broker.Refused, "unused_journal_required"):
            self.capture_preorder(digest)
        self.assertEqual(self.count_orders(), 1)


if __name__ == "__main__":
    unittest.main()
