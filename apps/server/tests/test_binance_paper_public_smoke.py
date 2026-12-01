"""No-network tests of the actual-public smoke's evidence acceptance boundary."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_public_smoke as smoke
from tools import binance_public_archive as archive


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "source": archive.SOURCE,
            "live_orders_enabled": False,
            "max_event_count": supervisor.MAX_PARTITION_EVENTS,
            "input_bar_count": 48,
            "archive_head_sha256": "a" * 64,
        }
        self.state = {"status": "paper_current", "last_report": self.report}
        self.evidence = {
            "samples": 1,
            "unhealthy_samples": 0,
            "deep_audits": 1,
            "last_status": "reported_current",
            "sampled_window_complete": False,
            "head_sha256": "b" * 64,
        }
        self.anchored = {**self.evidence, "independent_head_verified": True}
        self.result = {
            "mode": "local_paper_pilot_operator",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "continuous_uptime_proven": False,
            "sampled_window_complete": False,
            "archive_status": "caught_up",
            "paper_status": "paper_current",
            "sample_receipt_published": True,
            "evidence": self.evidence,
        }
        self.audit = {
            "verification": "independently_replayed_at_request",
            "status": "reported_current",
            "report_archive_head": "a" * 64,
        }

    def verify(self):
        return smoke.verify_observation(self.result, self.anchored, self.state, self.audit)

    def test_exact_closed_bar_start(self):
        step = archive.INTERVALS["1h"]
        boundary = 500_000 * step
        now = boundary + archive.CLOSE_GRACE_MS
        self.assertEqual(smoke.sample_start(now, "1h"), boundary - 48 * step)
        self.assertEqual(smoke.sample_start(now - 1, "1h"), boundary - 49 * step)

    def test_verified_observation_remains_paper_only(self):
        self.assertEqual(self.verify(), self.report)
        self.evidence["last_status"] = "risk_blocked"
        self.audit["status"] = "risk_blocked"
        self.assertEqual(self.verify(), self.report)

    def test_missing_or_unhealthy_evidence_refuses(self):
        original = copy.deepcopy(self.evidence)
        for key, value in (
            ("samples", 0),
            ("deep_audits", 0),
            ("unhealthy_samples", 1),
            ("last_status", "observer_refused"),
            ("sampled_window_complete", True),
        ):
            self.evidence.update(original)
            self.evidence[key] = value
            with self.assertRaises(supervisor.SupervisorError):
                self.verify()

    def test_mismatched_anchor_and_deep_audit_refuse(self):
        self.anchored["head_sha256"] = "c" * 64
        with self.assertRaises(supervisor.SupervisorError):
            self.verify()
        self.anchored["head_sha256"] = "b" * 64
        self.audit["verification"] = "persisted_head_match_only"
        with self.assertRaises(supervisor.SupervisorError):
            self.verify()


if __name__ == "__main__":
    unittest.main()
