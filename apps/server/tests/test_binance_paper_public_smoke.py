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

    def integrated_receipts(self):
        observed = {
            "mode": "local_paper_operations_check",
            "phase": "complete",
            "status": "reported_current",
            "paper_status": "reported_current",
            "current_observation_verified": True,
            "operator_attention_required": False,
            "market_request_performed": False,
            "atomic_observation": False,
            "continuous_uptime_proven": False,
            "profitability_proven": False,
            "actual_broker_authentication_verified": False,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "evidence": {
                "head_sha256": self.anchored["head_sha256"],
                "samples": 1,
                "local_receipt_chain_verified": True,
                "external_head_matched": True,
                "historical_sampled_window_complete": False,
            },
            "backup": {
                "bundle_sha256": "d" * 64,
                "digest_matches_local_receipt": True,
                "economic_replay_performed": False,
            },
        }
        archived = {
            "mode": smoke.retained.MODE,
            "head_sha256": self.anchored["head_sha256"],
            "manifest_sha256": "e" * 64,
            "samples": 1,
            "receipt_sequence_verified": True,
            "historical_sampled_window_complete": False,
            "first_qualifying_window": None,
            "current_health_verified": False,
            "continuous_uptime_proven": False,
            "profitability_proven": False,
            "active_session_restore_supported": False,
            "live_orders_enabled": False,
            "safe_to_submit": False,
        }
        return observed, archived, self.anchored, {"bundle_sha256": "d" * 64}

    def test_integrated_receipts_agree_without_authorizing_orders(self):
        observed, archived, anchored, verified = self.integrated_receipts()
        result = smoke.verify_operational_receipts(observed, archived, anchored, verified)
        self.assertTrue(result["historical_evidence_archive_verified"])
        self.assertTrue(result["operational_evidence_and_backup_verified"])
        self.assertEqual(result["historical_evidence_manifest_sha256"], "e" * 64)
        observed.update(
            status="risk_blocked", paper_status="risk_blocked", operator_attention_required=True
        )
        anchored["last_status"] = "risk_blocked"
        result = smoke.verify_operational_receipts(observed, archived, anchored, verified)
        self.assertEqual(result["operational_check_status"], "risk_blocked")

    def test_integrated_receipts_refuse_inconsistent_heads_and_unsafe_claims(self):
        for index, field, value in (
            (0, "current_observation_verified", False),
            (0, "operator_attention_required", True),
            (0, "safe_to_submit", True),
            (0, "profitability_proven", True),
            (1, "head_sha256", "f" * 64),
            (1, "active_session_restore_supported", True),
            (1, "receipt_sequence_verified", False),
            (1, "manifest_sha256", "invalid"),
            (3, "bundle_sha256", "f" * 64),
        ):
            inputs = self.integrated_receipts()
            inputs[index][field] = value
            with self.subTest(index=index, field=field):
                with self.assertRaises(supervisor.SupervisorError):
                    smoke.verify_operational_receipts(*inputs)

    def test_integrated_receipts_require_pinned_evidence_and_backup(self):
        for section, field, value in (
            ("evidence", "external_head_matched", False),
            ("evidence", "samples", 2),
            ("backup", "digest_matches_local_receipt", False),
            ("backup", "economic_replay_performed", True),
        ):
            inputs = self.integrated_receipts()
            inputs[0][section][field] = value
            with self.subTest(section=section, field=field):
                with self.assertRaises(supervisor.SupervisorError):
                    smoke.verify_operational_receipts(*inputs)


if __name__ == "__main__":
    unittest.main()
