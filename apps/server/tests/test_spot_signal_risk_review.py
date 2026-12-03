"""Network-free strategy bridge and multi-asset risk review regressions."""

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as review

STEP = 60_000
START = 1_700_000_040_000
NOW = START + 3 * STEP + archive.CLOSE_GRACE_MS


def bars(prices):
    return [
        {
            "open_ms": START + index * STEP,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": "1",
        }
        for index, price in enumerate(prices)
    ]


class SignalRiskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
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
        self.state = {
            "version": 1,
            "mode": "operator_supplied_spot_risk_snapshot",
            "account_ref": "a" * 64,
            "as_of_ms": NOW,
            "utc_day": review.utc_day(NOW),
            "day_start_equity": "1000",
            "peak_equity": "1000",
            "balances": [{"asset": "USDT", "free": "1000", "locked": "0"}],
            "marks": [{"asset": "BTC", "price": "20", "observed_ms": NOW}],
            "unresolved_orders": 0,
            "operator_stop": False,
        }
        self.window = {
            "identity": {"symbol": "BTCUSDT", "interval": "1m"},
            "archive_head_sha256": "b" * 64,
            "bars": bars(["10", "10", "20"]),
        }

    def evaluate(self, **overrides):
        options = {"side": "BUY", "quantity": "1", "limit_price": "20", "now": NOW}
        options.update(overrides)
        return review.review(self.window, self.policy, self.state, **options)

    def test_strategy_cross_and_safe_candidate_never_approve_order(self):
        result = self.evaluate()
        self.assertEqual(result["signal"]["side"], "BUY")
        self.assertEqual(result["decision"], "manual_review_candidate")
        self.assertEqual(result["reasons"], [])
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(result["live_orders_enabled"])
        self.assertFalse(result["risk_snapshot_authenticated"])
        self.assertEqual(result["risk"]["projected_total_exposure_bps"], 200)
        repeated = self.evaluate(quantity="2")
        self.assertEqual(result["review_id"], repeated["review_id"])

    def test_initial_warmup_is_not_a_new_cross(self):
        self.window["bars"] = bars(["10", "20", "30"])
        self.state["marks"][0]["price"] = "30"
        result = self.evaluate(limit_price="30")
        self.assertEqual(result["signal"]["side"], "HOLD")
        self.assertIn("no_matching_crossover", result["reasons"])

    def test_order_cap_fee_buffer_and_deviation(self):
        result = self.evaluate(quantity="5")
        self.assertIn("order_budget_exceeded", result["reasons"])
        self.assertIn("limit_deviation_from_mark", self.evaluate(limit_price="21")["reasons"])
        self.state["marks"][0]["price"] = "21"
        self.assertIn("mark_deviation_from_closed_bar", self.evaluate()["reasons"])

    def test_stop_unresolved_and_locked_assets_block(self):
        self.state["operator_stop"] = True
        self.state["unresolved_orders"] = 1
        self.state["balances"][0].update(free="999", locked="1")
        result = self.evaluate()
        self.assertTrue(
            {"operator_stop", "unresolved_order", "locked_asset_balance"}.issubset(
                result["reasons"]
            )
        )

    def test_loss_drawdown_and_cross_asset_exposure(self):
        self.state["day_start_equity"] = "1100"
        self.state["peak_equity"] = "1200"
        result = self.evaluate()
        self.assertIn("daily_loss_limit", result["reasons"])
        self.assertIn("drawdown_limit", result["reasons"])
        self.state["day_start_equity"] = "1000"
        self.state["peak_equity"] = "1000"
        self.state["balances"] = [
            {"asset": "ETH", "free": "4", "locked": "0"},
            {"asset": "USDT", "free": "600", "locked": "0"},
        ]
        self.state["marks"].append({"asset": "ETH", "price": "100", "observed_ms": NOW})
        self.assertIn("total_exposure_limit", self.evaluate()["reasons"])

    def test_sell_is_spot_only_and_requires_free_inventory(self):
        self.window["bars"] = bars(["10", "20", "10"])
        self.state["marks"][0]["price"] = "10"
        result = self.evaluate(side="SELL", limit_price="10")
        self.assertEqual(result["signal"]["side"], "SELL")
        self.assertIn("insufficient_base", result["reasons"])
        self.state["balances"] = [
            {"asset": "BTC", "free": "2", "locked": "0"},
            {"asset": "USDT", "free": "980", "locked": "0"},
        ]
        self.assertEqual(
            self.evaluate(side="SELL", limit_price="10")["decision"], "manual_review_candidate"
        )

    def test_stale_future_incomplete_and_malformed_inputs_refused(self):
        original = copy.deepcopy(self.state)
        self.state["as_of_ms"] = NOW - 120_001
        with self.assertRaisesRegex(broker.Refused, "stale_or_future_account"):
            self.evaluate()
        self.state = copy.deepcopy(original)
        self.state["marks"][0]["observed_ms"] = NOW + 1
        with self.assertRaisesRegex(broker.Refused, "stale_or_future_mark"):
            self.evaluate()
        self.state = copy.deepcopy(original)
        self.state["marks"] = []
        with self.assertRaisesRegex(broker.Refused, "missing_or_extra_asset_mark"):
            self.evaluate()
        self.state = original
        self.window["bars"][1]["open_ms"] += STEP
        with self.assertRaisesRegex(broker.Refused, "noncontiguous_signal_window"):
            self.evaluate()
        self.window["bars"] = bars(["10", "10", "20"])
        self.state["utc_day"] = "2000-01-01"
        with self.assertRaisesRegex(broker.Refused, "daily_baseline_not_current"):
            self.evaluate()

    def test_archive_adapter_validates_external_head_and_stop_marker(self):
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
        status = archive.status(path, clock=lambda: NOW)
        window = review.capture_window(path, status["head_sha256"], self.policy, clock=lambda: NOW)
        self.assertEqual(review.signal_from_window(window, self.policy, NOW)["side"], "BUY")
        with self.assertRaises(archive.ArchiveError):
            review.capture_window(path, "0" * 64, self.policy, clock=lambda: NOW)
        Path(str(path) + ".STOP").touch()
        with self.assertRaisesRegex(broker.Refused, "archive_not_current"):
            review.capture_window(path, status["head_sha256"], self.policy, clock=lambda: NOW)

    def test_cli_pins_inputs_and_refuses_duplicate_review_after_restart(self):
        output = self.root / "reviews"
        output.mkdir()
        paths = {}
        for key, value in (("policy", self.policy), ("risk", self.state)):
            path = self.root / (key + ".json")
            raw = json.dumps(value).encode("ascii")
            path.write_bytes(raw)
            paths[key] = (str(path), hashlib.sha256(raw).hexdigest())
        args = [
            "--archive",
            str(self.root / "archive.sqlite"),
            "--expected-archive-head",
            "b" * 64,
            "--policy",
            paths["policy"][0],
            "--expected-policy-sha256",
            paths["policy"][1],
            "--risk-snapshot",
            paths["risk"][0],
            "--expected-risk-sha256",
            paths["risk"][1],
            "--output-dir",
            str(output),
            "--side",
            "BUY",
            "--quantity",
            "1",
            "--limit-price",
            "20",
        ]
        with (
            patch.object(review, "capture_window", return_value=self.window),
            patch.object(archive, "now_ms", return_value=NOW),
        ):
            self.assertEqual(review.main(args), 0)
            files = list(output.glob("*.json"))
            self.assertEqual(len(files), 1)
            original = files[0].read_bytes()
            self.assertEqual(review.main(args), 2)
            self.assertEqual(files[0].read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
