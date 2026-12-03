"""Network-free read-only account/market risk capture regressions."""

import copy
import hashlib
import hmac
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_control_center as center
from tools import binance_live_risk_snapshot as snapshot
from tools import binance_public_archive as archive
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk

STEP = 60_000
START = 1_700_000_040_000
NOW = START + 3 * STEP + archive.CLOSE_GRACE_MS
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


class ReadOnlyCaptureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.journal = snapshot.live.order.OrderIntentJournal(self.root / "intent.sqlite")
        self.client = snapshot.ReadOnlyClient(KEY, SECRET, opener=self, clock=lambda: NOW)
        self.marks = snapshot.PublicMarks(opener=self)
        self.account_ref = hmac.new(
            SECRET.encode("ascii"), b"live-spot-account-v1:123", hashlib.sha256
        ).hexdigest()
        self.policy = {
            "version": 1,
            "base": "BTC",
            "interval": "1m",
            "strategy_id": "fixture-ma",
            "fast": 1,
            "slow": 2,
            "max_order_notional": "100",
            "max_total_exposure_bps": 3000,
            "max_asset_exposure_bps": 2000,
            "max_daily_loss_bps": 500,
            "max_drawdown_bps": 1000,
            "fee_buffer_bps": 20,
            "max_age_ms": 120_000,
            "max_price_deviation_bps": 100,
        }
        self.baseline = {
            "version": 1,
            "mode": "operator_supplied_equity_baseline",
            "account_ref": self.account_ref,
            "utc_day": risk.utc_day(NOW),
            "as_of_ms": NOW - 1000,
            "day_start_equity": "1000",
            "peak_equity": "1000",
        }
        self.permissions = dict(snapshot.READONLY_PERMISSIONS)
        self.balances = [
            {"asset": "BTC", "free": "0.1", "locked": "0"},
            {"asset": "ETH", "free": "1", "locked": "0"},
            {"asset": "USDT", "free": "988", "locked": "0"},
        ]
        self.open_orders = []
        self.mark_time = NOW - 500
        self.private_calls = []
        self.public_calls = []
        self.account_calls = 0
        self.change_account = False

    def open(self, request, timeout):
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(timeout, 10)
        url = urlsplit(request.full_url)
        self.assertEqual(url.scheme, "https")
        if url.netloc == "data-api.binance.vision":
            self.assertEqual(url.path, "/api/v3/trades")
            self.assertIsNone(request.get_header("X-mbx-apikey"))
            params = parse_qs(url.query)
            self.assertEqual(set(params), {"symbol", "limit"})
            self.assertEqual(params["limit"], ["1"])
            symbol = params["symbol"][0]
            self.public_calls.append(symbol)
            price = {"BTCUSDT": "20.000", "ETHUSDT": "10.000"}[symbol]
            return Response([{"id": 1, "price": price, "qty": "1", "time": self.mark_time}])
        self.assertEqual(url.netloc, "api.binance.com")
        self.private_calls.append(url.path)
        if url.path == "/api/v3/time":
            self.assertEqual(url.query, "")
            return Response({"serverTime": NOW})
        unsigned, signature = url.query.rsplit("&signature=", 1)
        self.assertEqual(
            signature, hmac.new(SECRET.encode(), unsigned.encode(), hashlib.sha256).hexdigest()
        )
        self.assertEqual(request.get_header("X-mbx-apikey"), KEY)
        self.assertEqual(parse_qs(unsigned)["timestamp"], [str(NOW)])
        if url.path == "/sapi/v1/account/apiRestrictions":
            return Response(self.permissions)
        if url.path == "/api/v3/openOrders":
            return Response(self.open_orders)
        if url.path == "/api/v3/account":
            self.account_calls += 1
            rows = [dict(row) for row in self.balances]
            if self.change_account and self.account_calls == 2:
                rows[-1]["free"] = "987"
            return Response(
                {
                    "accountType": "SPOT",
                    "uid": 123,
                    "updateTime": NOW - 1000,
                    "canTrade": True,
                    "canWithdraw": False,
                    "canDeposit": True,
                    "balances": rows,
                }
            )
        raise AssertionError("unexpected private route")

    def capture(self, **overrides):
        options = {"account_ref": self.account_ref, "journal_path": self.journal.path}
        options.update(overrides)
        return snapshot.capture(self.client, self.marks, self.policy, self.baseline, **options)

    def test_signed_account_and_unsigned_timestamped_marks(self):
        result = self.capture()
        self.assertEqual(self.public_calls, ["BTCUSDT", "ETHUSDT"])
        self.assertEqual(self.account_calls, 2)
        self.assertTrue(result["readonly_key_permissions_checked"])
        self.assertEqual(result["state"]["balances"], self.balances)
        self.assertEqual(result["state"]["marks"][0]["price"], "20")
        self.assertEqual(result["state"]["marks"][0]["observed_ms"], self.mark_time)
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(result["equity_baseline_verified"])
        self.assertFalse(result["atomic_broker_snapshot"])
        self.assertEqual(self.journal.audit_integrity()["intent_count"], 0)

    def test_readonly_transport_rejects_post_and_other_private_routes(self):
        for method, route in (
            ("POST", "/api/v3/order"),
            ("POST", "/api/v3/order/test"),
            ("GET", "/api/v3/myTrades"),
        ):
            with self.assertRaisesRegex(broker.Refused, "readonly_route_refused"):
                self.client._request(method, route)
        self.assertEqual(self.private_calls, [])

    def test_trading_enabled_key_refused_before_account_and_public_marks(self):
        self.permissions["enableSpotAndMarginTrading"] = True
        with self.assertRaisesRegex(broker.Refused, "readonly_permissions_required"):
            self.capture()
        self.assertEqual(self.account_calls, 0)
        self.assertEqual(self.public_calls, [])

    def test_changed_account_and_open_orders_refused(self):
        self.change_account = True
        with self.assertRaisesRegex(broker.Refused, "account_changed_during_capture"):
            self.capture()
        self.change_account = False
        self.open_orders = [{"symbol": "BTCUSDT"}]
        with self.assertRaisesRegex(broker.Refused, "existing_open_orders"):
            self.capture()

    def test_stale_and_future_marks_refused(self):
        for stamp in (NOW - self.policy["max_age_ms"] - 1, NOW + 1):
            self.mark_time = stamp
            with self.assertRaisesRegex(broker.Refused, "public_mark_unverified"):
                self.capture()

    def test_baseline_scope_and_stop_marker_refused(self):
        self.baseline["account_ref"] = "0" * 64
        with self.assertRaisesRegex(broker.Refused, "baseline_account_mismatch"):
            self.capture()
        self.baseline["account_ref"] = self.account_ref
        self.baseline["utc_day"] = "2000-01-01"
        with self.assertRaisesRegex(broker.Refused, "baseline_day_mismatch"):
            self.capture()
        self.baseline["utc_day"] = risk.utc_day(NOW)
        Path(str(self.journal.path) + ".STOP").touch()
        with self.assertRaisesRegex(broker.Refused, "operator_stop"):
            self.capture()
        self.assertEqual(self.account_calls, 0)

    def integrated_fixture(self):
        path = self.root / "archive.sqlite"
        archive.create(path, "BTCUSDT", "1m", START, 2)
        prices = ["10", "10", "20"]

        def fetch(route, params):
            if route == "time":
                return {"serverTime": NOW}
            rows = []
            for index in range(params["limit"]):
                stamp = params["startTime"] + index * STEP
                price = prices[(stamp - START) // STEP]
                rows.append(
                    [
                        stamp,
                        price,
                        price,
                        price,
                        price,
                        "1",
                        stamp + STEP - 1,
                        "0",
                        1,
                        "0",
                        "0",
                        "0",
                    ]
                )
            return rows

        self.assertEqual(archive.sync_once(path, fetch=fetch, clock=lambda: NOW), "caught_up")
        head = archive.status(path, clock=lambda: NOW)["head_sha256"]
        result = snapshot.integrated_review(
            self.client,
            self.marks,
            self.policy,
            self.baseline,
            account_ref=self.account_ref,
            journal_path=self.journal.path,
            archive_path=path,
            archive_head=head,
            side="BUY",
            quantity="1",
            limit_price="20",
        )
        return path, result, fetch

    def test_integrated_archive_risk_review_remains_non_executable(self):
        _, result, _ = self.integrated_fixture()
        self.assertEqual(result["review"]["signal"]["side"], "BUY")
        self.assertEqual(result["review"]["decision"], "manual_review_candidate")
        self.assertEqual(result["review"]["risk"]["current_exposure_bps"], 120)
        self.assertFalse(result["review"]["risk_snapshot_authenticated"])
        self.assertFalse(result["review"]["safe_to_submit"])
        self.assertFalse(result["safe_to_submit"])

    def control_center_fixture(self):
        path, receipt, fetch = self.integrated_fixture()
        policy_sha = hashlib.sha256(broker.canonical(self.policy)).hexdigest()
        baseline_sha = hashlib.sha256(broker.canonical(self.baseline)).hexdigest()
        receipt.update(policy_sha256=policy_sha, baseline_sha256=baseline_sha)
        return path, receipt, fetch, policy_sha, baseline_sha

    def audit_report(self, path, receipt, policy_sha, baseline_sha, *, now=NOW):
        window = center.retained_window(path, receipt, self.policy)
        return center.audit_capture(
            receipt,
            self.policy,
            self.baseline,
            window,
            policy_sha=policy_sha,
            baseline_sha=baseline_sha,
            now=now,
        )

    def test_control_center_replays_strategy_and_values_portfolio(self):
        path, receipt, _, policy_sha, baseline_sha = self.control_center_fixture()
        result = self.audit_report(path, receipt, policy_sha, baseline_sha)
        self.assertEqual(result["estimated_equity_usdt"], "1000")
        self.assertEqual(result["status"], "retained_recent_observation")
        self.assertTrue(result["review_recomputed"])
        self.assertFalse(result["current_account_verified"])
        self.assertFalse(result["safe_to_submit"])
        page = center.render(result)
        self.assertIn("1000 USDT", page)
        self.assertIn("수동 검토 후보", page)
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("<script", page)

    def test_control_center_refuses_changed_metrics_and_safety_flags(self):
        path, receipt, _, policy_sha, baseline_sha = self.control_center_fixture()
        altered = copy.deepcopy(receipt)
        altered["review"]["risk"]["drawdown_bps"] = 500
        with self.assertRaisesRegex(broker.Refused, "review_replay_mismatch"):
            self.audit_report(path, altered, policy_sha, baseline_sha)
        altered = copy.deepcopy(receipt)
        altered["safe_to_submit"] = True
        with self.assertRaisesRegex(broker.Refused, "invalid_capture_safety_flag"):
            self.audit_report(path, altered, policy_sha, baseline_sha)

    def test_control_center_stale_and_stopped_records_are_historical(self):
        path, receipt, _, policy_sha, baseline_sha = self.control_center_fixture()
        stale = self.audit_report(
            path, receipt, policy_sha, baseline_sha, now=NOW + self.policy["max_age_ms"] + 1
        )
        self.assertEqual(stale["status"], "historical_only")
        Path(str(path) + ".STOP").touch()
        stopped = self.audit_report(path, receipt, policy_sha, baseline_sha)
        self.assertEqual(stopped["status"], "historical_only")
        self.assertTrue(stopped["archive_observation"]["stopped"])

    def test_control_center_can_replay_old_prefix_after_archive_advances(self):
        path, receipt, _, policy_sha, baseline_sha = self.control_center_fixture()

        def fetch(route, params):
            if route == "time":
                return {"serverTime": NOW + STEP}
            rows = []
            for index in range(params["limit"]):
                stamp = params["startTime"] + index * STEP
                rows.append(
                    [
                        stamp,
                        "20",
                        "20",
                        "20",
                        "20",
                        "1",
                        stamp + STEP - 1,
                        "0",
                        1,
                        "0",
                        "0",
                        "0",
                    ]
                )
            return rows

        self.assertEqual(
            archive.sync_once(path, fetch=fetch, clock=lambda: NOW + STEP), "caught_up"
        )
        result = self.audit_report(path, receipt, policy_sha, baseline_sha, now=NOW + STEP)
        self.assertEqual(result["status"], "historical_only")
        self.assertTrue(result["archive_observation"]["newer_bars_present"])
        self.assertTrue(result["review_recomputed"])

    def test_control_center_cli_refuses_bad_digest_and_existing_output(self):
        path, receipt, _, policy_sha, baseline_sha = self.control_center_fixture()
        args = ["--archive", str(path), "--output", str(self.root / "center.html")]
        for name, value in (
            ("capture", receipt),
            ("policy", self.policy),
            ("baseline", self.baseline),
        ):
            target = self.root / (name + ".json")
            digest = broker.publish(target, value)
            args.extend(["--" + name, str(target), "--" + name + "-sha256", digest])
        with patch.object(broker, "now_ms", return_value=NOW):
            self.assertEqual(center.main(args), 0)
            output = self.root / "center.html"
            original = output.read_bytes()
            self.assertEqual(center.main(args), 2)
            self.assertEqual(output.read_bytes(), original)
            args[3] = str(self.root / "another.html")
            args[-1] = "0" * 64
            self.assertEqual(center.main(args), 2)
            self.assertFalse((self.root / "another.html").exists())
        self.assertEqual(
            self.audit_report(path, receipt, policy_sha, baseline_sha)["status"],
            "retained_recent_observation",
        )


if __name__ == "__main__":
    unittest.main()
