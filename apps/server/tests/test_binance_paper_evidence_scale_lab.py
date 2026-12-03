"""Bounded regression of the disposable evidence-volume benchmark."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_evidence_scale_lab as lab
from tools import binance_paper_forward_supervisor as supervisor


class EvidenceScaleLabTests(unittest.TestCase):
    def test_short_fixture_uses_normal_receipt_and_archive_verification(self):
        result = lab.run(samples=3)
        self.assertEqual(result["mode"], "synthetic_paper_evidence_scale_lab")
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["strategy_count"], 8)
        self.assertEqual(result["fixture_bar_count"], 58)
        self.assertEqual(result["synthetic_clock_span_ms"], 600_000)
        self.assertFalse(result["synthetic_window_replayed"])
        self.assertTrue(result["tamper_refused"])
        self.assertGreater(result["standalone_database_bytes"], 0)
        self.assertGreater(result["retained_receipt_bytes"], 0)
        self.assertEqual(
            set(result["timings_ms"]),
            {
                "fixture_seed_ms",
                "full_receipt_replay_ms",
                "audit_append_and_receipt_ms",
                "portable_capture_ms",
                "portable_verify_ms",
            },
        )
        for elapsed in result["timings_ms"].values():
            self.assertGreaterEqual(elapsed, 0)
        for flag in (
            "actual_elapsed_pilot_verified",
            "actual_rust_economic_replay_performed",
            "market_request_performed",
            "full_pilot_storage_capacity_proven",
            "profitability_proven",
            "live_orders_enabled",
            "safe_to_submit",
        ):
            self.assertIs(result[flag], False)

    def test_benchmark_bounds_refuse_invalid_sizes(self):
        for count in (0, 1, True, 2.5, lab.SAMPLES + 1):
            with self.subTest(count=count):
                with self.assertRaisesRegex(supervisor.SupervisorError, "invalid_fixture_size"):
                    lab.run(samples=count)


if __name__ == "__main__":
    unittest.main()
