"""Run the combined decision against the real offline review components."""

import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from test_binance_testnet_terminal_review import fixtures

from tools import binance_testnet_combined_review as combined
from tools import binance_testnet_readonly as broker


def run(before, after, coverage, terminal=None):
    inputs = dict(zip(combined.DIGEST_FIELDS, (before, after, coverage)))
    if terminal is not None:
        inputs["terminal_sha256"] = terminal
    digests = {
        name: hashlib.sha256(broker.canonical(value)).hexdigest() for name, value in inputs.items()
    }
    return combined.review(before, after, coverage, terminal, expected_digests=digests)


class CombinedIntegrationTests(unittest.TestCase):
    def test_terminal_only(self):
        result = run(*fixtures())
        self.assertTrue(result["combined_scoped_review_pass"])
        self.assertFalse(result["safe_to_submit"])

    def test_missing_terminal(self):
        result = run(*fixtures()[:3])
        self.assertFalse(result["combined_scoped_review_pass"])
        self.assertEqual(result["terminal_orders_required"], 1)

    def test_mixed_orders(self):
        before, after, coverage, terminal = fixtures()
        trade = copy.deepcopy(after["trades"][0])
        trade.update(trade_id=2, order_id=3)
        order = copy.deepcopy(terminal["orders"][0])
        order.update(order_id=3, status="PARTIALLY_FILLED", original_qty="2")
        for data in (after, coverage):
            data["trades"].append(copy.deepcopy(trade))
            data["open_orders"] = [copy.deepcopy(order)]
            data["balances"] = broker.normalize_balances(
                [
                    {"asset": "BTC", "free": "2", "locked": "0"},
                    {"asset": "USDT", "free": "80", "locked": "0"},
                ]
            )
        result = run(before, after, coverage, terminal)
        self.assertTrue(result["combined_scoped_review_pass"])
        self.assertEqual(result["visible_orders_observed"], 1)
        self.assertEqual(result["terminal_orders_matched"], 1)
        after["open_orders"][0]["cumulative_quote_qty"] = "11"
        result = run(before, after, coverage, terminal)
        self.assertFalse(result["combined_scoped_review_pass"])
        self.assertIn("visible_order_review_blocked", result["blockers"])

    def test_balance_failure_cannot_be_overridden_by_terminal_match(self):
        before, after, coverage, terminal = fixtures()
        after["balances"][0]["free"] = "2"
        result = run(before, after, coverage, terminal)
        self.assertFalse(result["combined_scoped_review_pass"])
        self.assertTrue(result["terminal_subset_resolved"])
        self.assertIn("balance_or_scope_review_blocked", result["blockers"])

    def test_cli_checks_all_digests_before_publication_and_never_authenticates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = []
            for name, value in zip(("before", "after", "coverage", "terminal"), fixtures()):
                path = root / f"{name}.json"
                sha = broker.publish(path, value)
                args.extend([f"--{name}", str(path), f"--{name}-sha256", sha])
            output = root / "combined.json"
            args.extend(["--output", str(output)])
            with patch.object(broker, "TestnetReader") as reader:
                bad = list(args)
                bad[15] = "0" * 64
                self.assertEqual(combined.main(bad), 3)
                self.assertFalse(output.exists())
                self.assertEqual(combined.main(args), 0)
                original = output.read_bytes()
                report = broker.decode(original)
                self.assertTrue(report["combined_scoped_review_pass"])
                self.assertFalse(report["safe_to_submit"])
                self.assertEqual(combined.main(args), 3)
                self.assertEqual(output.read_bytes(), original)
                reader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
