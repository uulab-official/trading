"""Pinned public-study research review regressions, offline only."""

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive
from tools import paper_research_review as gate

POLICY = ROOT / "apps/server/config/paper_research_review_example.json"
STUDY = ROOT / "apps/server/tests/fixtures/public_study_20261130.json"


class ResearchReviewTests(unittest.TestCase):
    def setUp(self):
        self.policy = json.loads(POLICY.read_text())
        self.study = json.loads(STUDY.read_text())

    def test_actual_previous_public_study_is_blocked(self):
        report = gate.review(self.policy, [self.study])
        self.assertEqual(report["decision"], "blocked")
        reasons = report["findings"][0]["reasons"]
        self.assertIn("mean_return_below_threshold", reasons)
        self.assertIn("insufficient_holdout_fills", reasons)
        self.assertIn("holdout_return_below_threshold", reasons)
        self.assertIn("insufficient_positive_fold_ratio", reasons)
        self.assertFalse(report["operational_approval"])
        self.assertFalse(report["safe_to_submit"])

    def passing_fixture(self):
        value = copy.deepcopy(self.study)
        value["development"].update(mean_test_return_bps=10, positive_test_folds=5)
        value["holdout"].update(return_bps=10, fills=2, max_sampled_drawdown_bps=50)
        return value

    def test_even_passing_research_never_approves_operation(self):
        self.policy["min_studies"] = 1
        report = gate.review(self.policy, [self.passing_fixture()])
        self.assertEqual(report["decision"], "candidate_for_further_review")
        self.assertFalse(report["operational_approval"])
        self.assertFalse(report["automatic_strategy_promotion"])
        self.assertFalse(report["live_orders_enabled"])

    def test_duplicate_or_overlapping_windows_are_refused(self):
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [self.study, self.study])
        other = copy.deepcopy(self.study)
        other["holdout_date"] = "2025-01-02"
        other["plan_file_sha256"] = "1" * 64
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [self.study, other])

    def test_different_strategy_or_template_is_not_a_consistent_candidate(self):
        self.policy["min_studies"] = 2
        first = self.passing_fixture()
        other = copy.deepcopy(first)
        other["holdout_date"] = "2025-02-01"
        other["plan_file_sha256"] = "1" * 64
        other["template_sha256"] = "2" * 64
        other["holdout"]["strategy"] = "ma-5-20"
        result = gate.review(self.policy, [first, other])
        self.assertIn("different_research_assumptions", result["reasons"])
        self.assertIn("no_consistent_frozen_candidate", result["reasons"])
        self.assertEqual(result["decision"], "blocked")

    def test_unsafe_flags_invalid_policy_and_empty_fold_fabrication_are_refused(self):
        value = self.passing_fixture()
        value["safe_to_submit"] = True
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [value])
        value = self.passing_fixture()
        value["development"].update(evaluated_folds=0, positive_test_folds=0, skipped_folds=7)
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [value])
        self.policy["min_mean_test_return_bps"] = 0
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [self.study])

    def test_extended_holdout_overlap_checks_include_the_entire_reserved_period(self):
        first = self.passing_fixture()
        first.update(holdout_days=7, holdout_bars=168, total_bars=480)
        other = copy.deepcopy(first)
        other["holdout_date"] = "2025-01-20"
        other["plan_file_sha256"] = "2" * 64
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [first, other])
        other["holdout_date"] = "2025-01-21"
        report = gate.review(self.policy, [first, other])
        self.assertEqual(report["studies"], 2)
        other["holdout_days"] = 6
        with self.assertRaises(archive.ArchiveError):
            gate.review(self.policy, [first, other])

    def test_zero_fill_holdout_cannot_report_profit_fee_or_drawdown(self):
        for field in ("return_bps", "fees_atoms", "max_sampled_drawdown_bps"):
            value = copy.deepcopy(self.study)
            value["holdout"][field] = 1
            with self.subTest(field=field):
                with self.assertRaisesRegex(archive.ArchiveError, "inconsistent_zero_fill_holdout"):
                    gate.review(self.policy, [value])

    def test_descriptive_metrics_distinguish_missing_flat_and_negative_windows(self):
        flat = copy.deepcopy(self.study)
        losing = self.passing_fixture()
        losing["holdout_date"] = "2025-02-01"
        losing["plan_file_sha256"] = "1" * 64
        losing["holdout"].update(return_bps=-100, fees_atoms=200, fills=2)
        missing = copy.deepcopy(self.study)
        missing["holdout_date"] = "2025-03-01"
        missing["plan_file_sha256"] = "2" * 64
        missing["holdout"] = None
        report = gate.review(self.policy, [missing, flat, losing])
        metrics = report["descriptive_metrics"]
        self.assertEqual(metrics["development"]["evaluated_folds"], 21)
        self.assertEqual(metrics["development"]["positive_test_folds"], 7)
        self.assertEqual(metrics["holdout"]["evaluated_windows"], 2)
        self.assertEqual(metrics["holdout"]["missing_windows"], 1)
        self.assertEqual(metrics["holdout"]["flat_return_windows"], 1)
        self.assertEqual(metrics["holdout"]["negative_return_windows"], 1)
        self.assertEqual(metrics["holdout"]["total_simulated_fills"], 2)
        self.assertEqual(metrics["holdout"]["worst_return_bps"], -100)
        self.assertEqual(metrics["holdout"]["best_return_bps"], 0)
        self.assertEqual(report["findings"][1]["holdout"]["fees_atoms"], 200)
        self.assertIsNone(report["findings"][2]["holdout"])
        self.assertFalse(metrics["compounded_return_computed"])
        self.assertFalse(report["safe_to_submit"])

    def test_external_exact_digest_required_and_tampering_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "study.json"
            raw = STUDY.read_bytes()
            path.write_bytes(raw)
            expected = hashlib.sha256(raw).hexdigest()
            self.assertEqual(gate.read_pinned(path, expected), self.study)
            path.write_bytes(raw + b" ")
            with self.assertRaises(archive.ArchiveError):
                gate.read_pinned(path, expected)


if __name__ == "__main__":
    unittest.main()
