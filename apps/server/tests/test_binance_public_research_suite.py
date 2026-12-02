"""Fixed dates, pinned assumptions and suite refusal tests. No public requests."""

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive
from tools import binance_public_research_suite as suite
from tools import binance_public_research_trial as study
from tools import paper_cost_comparison as comparison
from tools import paper_cost_pair as pair
from tools import paper_pair_report as pair_report

POLICY = ROOT / "apps/server/config/paper_research_review_example.json"
FIXTURE = ROOT / "apps/server/tests/fixtures/public_study_20261130.json"


class SuiteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.binary = self.root / "fixture"
        self.binary.write_bytes(b"fixture-binary")
        self.binary.chmod(0o700)
        self.output = self.root / "suite"
        self.policy = self.root / "policy.json"
        self.policy.write_bytes(POLICY.read_bytes())
        self.policy_sha = hashlib.sha256(self.policy.read_bytes()).hexdigest()
        self.seen = []

    def run_window(self, binary, directory, *, start, extended=False, cost_stress=False):
        self.assertEqual(binary, self.binary)
        self.assertTrue((self.output / "suite-plan.json").is_file())
        self.assertFalse((self.output / "suite-summary.json").exists())
        self.seen.append(start)
        value = json.loads(FIXTURE.read_text())
        days = study.EXTENDED_DEVELOPMENT_DAYS if extended else study.DEVELOPMENT_DAYS
        value["holdout_date"] = (start + timedelta(days=days)).isoformat()
        if extended:
            value.update(
                development_days=21,
                development_bars=504,
                holdout_days=7,
                holdout_bars=168,
                total_bars=672,
            )
        value["plan_file_sha256"] = f"{len(self.seen):064x}"
        value["template_sha256"] = hashlib.sha256(
            archive.canonical(study.research_template(cost_stress)).encode("ascii")
        ).hexdigest()
        value["cost_profile"] = "doubled_cost" if cost_stress else "baseline"
        directory.mkdir()
        study.publish(directory / "summary.json", value)
        return value

    def run_suite(self, runner=None, *, extended=False, cost_stress=False):
        return suite.suite(
            self.binary,
            self.output,
            self.policy,
            self.policy_sha,
            study_runner=runner or self.run_window,
            extended=extended,
            cost_stress=cost_stress,
        )

    def test_all_fixed_windows_run_even_when_first_study_is_negative(self):
        result = self.run_suite()
        self.assertEqual(self.seen, list(study.STUDY_STARTS))
        self.assertEqual(result["total_bars"], 1008)
        self.assertEqual(result["review"]["studies"], 3)
        self.assertEqual(result["review"]["decision"], "blocked")
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(result["operational_approval"])
        self.assertFalse(result["statistical_independence_proven"])
        self.assertEqual(result, json.loads((self.output / "suite-summary.json").read_text()))

    def test_extended_profile_scores_all_three_seven_day_holdouts(self):
        result = self.run_suite(extended=True)
        self.assertEqual(self.seen, list(study.EXTENDED_STARTS))
        self.assertEqual(result["total_bars"], 2016)
        self.assertEqual(result["mode"], "fixed_extended_holdout_public_paper_research")
        self.assertTrue(all(item["holdout_days"] == 7 for item in result["windows"]))
        self.assertEqual(result["review"]["studies"], 3)
        self.assertEqual(result["review"]["decision"], "blocked")
        plan = json.loads((self.output / "suite-plan.json").read_text())
        self.assertEqual(plan["holdout_bars"], 168)
        self.assertEqual(plan["walk_forward_test_bars"], 24)
        self.assertFalse(result["operational_approval"])

    def test_market_context_uses_only_reserved_bars_and_exact_price_arithmetic(self):
        start = 3_600_000 * 10
        bars = [
            {
                "open_ms": start + i * 3_600_000,
                "open": opening,
                "high": high,
                "low": low,
                "close": close,
                "volume": "1",
            }
            for i, (opening, high, low, close) in enumerate(
                (
                    ("10", "100", "10", "100"),
                    ("100", "120", "90", "120"),
                    ("120", "120", "102", "102"),
                )
            )
        ]
        envelope = {"scenario": {"bars": bars}}
        result = study.holdout_price_context(envelope, start + 3_600_000, 2)
        self.assertEqual(result["opening_price"], "100")
        self.assertEqual(result["closing_price"], "102")
        self.assertEqual(result["gross_price_return_bps"], 200)
        self.assertEqual(result["sampled_price_drawdown_bps"], 1500)
        self.assertEqual(result["regime"], "rising")
        self.assertFalse(result["costs_included"])
        self.assertFalse(result["executable_benchmark"])
        self.assertEqual(result["cash_reference_return_bps"], 0)
        bars[-1]["close"] = "99"
        bars[-1]["low"] = "99"
        result = study.holdout_price_context(envelope, start + 3_600_000, 2)
        self.assertEqual(result["regime"], "falling")
        self.assertEqual(result["gross_price_return_bps"], -100)
        bars[-1]["open_ms"] += 3_600_000
        with self.assertRaises(archive.ArchiveError):
            study.holdout_price_context(envelope, start + 3_600_000, 2)

    def test_suite_retains_context_without_using_it_to_select_a_strategy(self):
        def contextual(binary, directory, *, start):
            value = self.run_window(binary, directory, start=start)
            value["market_context"] = {"method": study.PRICE_CONTEXT_METHOD}
            (directory / "summary.json").write_text(archive.canonical(value))
            return value

        result = self.run_suite(contextual)
        self.assertFalse(result["market_context_used_for_selection"])
        self.assertEqual(result["review"]["decision"], "blocked")
        self.assertTrue(
            all(
                item["market_context"]["method"] == study.PRICE_CONTEXT_METHOD
                for item in result["windows"]
            )
        )
        plan = json.loads((self.output / "suite-plan.json").read_text())
        self.assertEqual(plan["market_context_method"], study.PRICE_CONTEXT_METHOD)

    def test_cost_stress_is_pinned_and_never_mutates_baseline(self):
        before = archive.canonical(study.TEMPLATE)
        result = self.run_suite(extended=True, cost_stress=True)
        self.assertEqual(result["cost_profile"], "doubled_cost")
        self.assertEqual(result["fee_bps"], 20)
        self.assertEqual(result["slippage_bps"], 10)
        self.assertEqual(result["total_bars"], 2016)
        self.assertEqual(result["review"]["decision"], "blocked")
        self.assertFalse(result["safe_to_submit"])
        plan = json.loads((self.output / "suite-plan.json").read_text())
        self.assertEqual(plan["cost_profile"], "doubled_cost")
        self.assertEqual(plan["template_sha256"], result["template_sha256"])
        self.assertEqual(archive.canonical(study.TEMPLATE), before)
        self.assertEqual(study.research_template()["execution"]["fee_bps"], 10)
        self.assertEqual(study.research_template()["execution"]["slippage_bps"], 5)

    def test_stress_profile_rejects_baseline_summary(self):
        def wrong(binary, directory, *, start, extended=False, cost_stress=False):
            self.assertTrue(cost_stress)
            return self.run_window(binary, directory, start=start, extended=extended)

        with self.assertRaises(archive.ArchiveError):
            self.run_suite(wrong, extended=True, cost_stress=True)
        self.assertEqual(len(self.seen), 1)
        self.assertFalse((self.output / "suite-summary.json").exists())

    def paired_reports(self, runner=None):
        baseline = self.run_suite(runner)
        self.output = self.root / "stress"
        self.seen = []
        stress = self.run_suite(runner, cost_stress=True)
        return baseline, stress

    def test_matched_cost_comparison_preserves_negative_research(self):
        baseline, stress = self.paired_reports()
        result = comparison.compare(baseline, stress)
        self.assertEqual(result["decision"], "blocked")
        self.assertIn("baseline_review_blocked", result["reasons"])
        self.assertIn("stress_holdout_not_positive_and_active", result["reasons"])
        self.assertEqual(len(result["windows"]), 3)
        self.assertEqual(result["windows"][0]["pipeline_return_delta_bps"], 0)
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(result["causal_cost_effect_proven"])

    def test_cost_comparison_refuses_mismatched_evidence(self):
        baseline, stress = self.paired_reports()
        for field in ("binary_sha256", "policy_file_sha256"):
            altered = copy.deepcopy(stress)
            altered[field] = "f" * 64
            with self.subTest(field=field), self.assertRaises(archive.ArchiveError):
                comparison.compare(baseline, altered)
        altered = copy.deepcopy(stress)
        altered["windows"][0]["full_manifest_sha256"] = "f" * 64
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)
        altered = copy.deepcopy(stress)
        altered["fee_bps"] = 19
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)

    def test_cost_comparison_refuses_false_review_or_unsafe_flags(self):
        baseline, stress = self.paired_reports()
        altered = copy.deepcopy(stress)
        altered["review"]["findings"][0]["holdout"]["return_bps"] = 50
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)
        altered = copy.deepcopy(stress)
        altered["review"]["decision"] = "candidate_for_further_review"
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)
        altered = copy.deepcopy(stress)
        altered["safe_to_submit"] = True
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)

    def test_positive_cost_comparison_remains_diagnostic_only(self):
        def positive(binary, directory, *, start, cost_stress=False):
            value = self.run_window(binary, directory, start=start, cost_stress=cost_stress)
            value["development"].update(mean_test_return_bps=10, positive_test_folds=5)
            value["holdout"].update(
                fills=2, return_bps=10 if cost_stress else 20, fees_atoms=100
            )
            (directory / "summary.json").write_text(archive.canonical(value))
            return value

        baseline, stress = self.paired_reports(positive)
        result = comparison.compare(baseline, stress)
        self.assertEqual(result["decision"], "diagnostic_only_further_review")
        self.assertEqual(result["windows"][0]["pipeline_return_delta_bps"], -10)
        self.assertFalse(result["automatic_strategy_promotion"])
        self.assertFalse(result["operational_approval"])
        self.assertFalse(result["live_orders_enabled"])

    def test_retained_cost_suite_requires_exact_plan_and_window_files(self):
        baseline, stress = self.paired_reports()
        for folder, profile, expected in (
            ("suite", "baseline", baseline),
            ("stress", "doubled_cost", stress),
        ):
            path = self.root / folder / "suite-summary.json"
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(comparison.read_retained_suite(path, digest, profile), expected)

        path = self.root / "suite" / "suite-summary.json"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        plan = path.parent / "suite-plan.json"
        original = plan.read_bytes()
        plan.write_bytes(original + b" ")
        with self.assertRaises(archive.ArchiveError):
            comparison.read_retained_suite(path, digest, "baseline")
        plan.write_bytes(original)
        window = path.parent / "window-1" / "summary.json"
        original = window.read_bytes()
        window.write_bytes(original + b" ")
        with self.assertRaises(archive.ArchiveError):
            comparison.read_retained_suite(path, digest, "baseline")
        window.unlink()
        with self.assertRaises(OSError):
            comparison.read_retained_suite(path, digest, "baseline")

    def test_cost_review_rejects_fabricated_global_reasons_and_duplicate_plans(self):
        baseline, stress = self.paired_reports()
        altered = copy.deepcopy(stress)
        altered["review"]["reasons"].append("unverified_claim")
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)
        altered = copy.deepcopy(stress)
        altered["windows"][1]["plan_file_sha256"] = altered["windows"][0]["plan_file_sha256"]
        with self.assertRaises(archive.ArchiveError):
            comparison.compare(baseline, altered)

    def run_pair(self, runner=None, *, extended=False):
        root = self.root / "pair"

        def run_window(binary, directory, *, start, extended=False, cost_stress=False):
            self.output = directory.parent
            self.assertTrue((root / "pair-plan.json").is_file())
            self.assertFalse((root / "pair-summary.json").exists())
            return (runner or self.run_window)(
                binary, directory, start=start, extended=extended, cost_stress=cost_stress
            )

        return pair.paired_suite(
            self.binary,
            root,
            self.policy,
            self.policy_sha,
            extended=extended,
            study_runner=run_window,
        )

    def test_pair_keeps_all_windows_and_blocked_result(self):
        result = self.run_pair(extended=True)
        root = self.root / "pair"
        self.assertEqual(self.seen, list(study.EXTENDED_STARTS) * 2)
        self.assertEqual(result["decision"], "blocked")
        self.assertTrue(result["both_profiles_completed"])
        self.assertTrue(result["retained_plan_and_window_files_verified"])
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(result["operational_approval"])
        self.assertEqual(result, json.loads((root / "pair-summary.json").read_text()))
        self.assertEqual(
            result["pair_plan_sha256"],
            hashlib.sha256((root / "pair-plan.json").read_bytes()).hexdigest(),
        )
        for folder, key in (("baseline", "baseline_sha256"), ("stress", "stress_sha256")):
            path = root / folder / "suite-summary.json"
            self.assertEqual(result[key], hashlib.sha256(path.read_bytes()).hexdigest())
        plan = json.loads((root / "pair-plan.json").read_text())
        self.assertEqual(plan["profiles"]["doubled_cost"]["fee_bps"], 20)
        self.assertTrue(all(item["holdout_days"] == 7 for item in plan["windows"]))

    def test_pair_preserves_baseline_if_second_profile_fails(self):
        def failed(binary, directory, *, start, extended=False, cost_stress=False):
            if cost_stress:
                raise archive.ArchiveError("fixture_failure")
            return self.run_window(binary, directory, start=start, extended=extended)

        with self.assertRaisesRegex(archive.ArchiveError, "fixture_failure"):
            self.run_pair(failed)
        root = self.root / "pair"
        self.assertTrue((root / "baseline" / "suite-summary.json").is_file())
        self.assertTrue((root / "stress" / "suite-plan.json").is_file())
        self.assertFalse((root / "pair-summary.json").exists())
        with self.assertRaisesRegex(archive.ArchiveError, "research_output_exists"):
            self.run_pair()

    def test_pair_rechecks_baseline_after_stress(self):
        def tampered(binary, directory, *, start, extended=False, cost_stress=False):
            if cost_stress and start == study.STUDY_STARTS[0]:
                path = self.root / "pair" / "baseline" / "window-1" / "summary.json"
                path.write_bytes(path.read_bytes() + b" ")
            return self.run_window(
                binary, directory, start=start, extended=extended, cost_stress=cost_stress
            )

        with self.assertRaisesRegex(archive.ArchiveError, "review_digest_mismatch"):
            self.run_pair(tampered)
        self.assertFalse((self.root / "pair" / "pair-summary.json").exists())

    def test_pair_report_reaudits_and_renders_blocked_result(self):
        self.run_pair(extended=True)
        root = self.root / "pair"
        plan_sha = hashlib.sha256((root / "pair-plan.json").read_bytes()).hexdigest()
        summary_sha = hashlib.sha256((root / "pair-summary.json").read_bytes()).hexdigest()
        report = pair_report.audit(root, plan_sha, summary_sha)
        self.assertEqual(report["decision"], "blocked")
        self.assertFalse(report["safe_to_submit"])
        self.assertEqual(report["market"], "BTCUSDT")
        page = pair_report.render(report)
        self.assertIn("BTCUSDT", page)
        self.assertIn("연구 기준 미충족", page)
        self.assertIn("default-src 'none'", page)
        self.assertNotIn("<script", page)
        self.assertIn(summary_sha, page)
        self.assertIn("0.00%", page)
        output = self.root / "report.html"
        args = [
            "--directory",
            str(root),
            "--expected-plan-sha256",
            plan_sha,
            "--expected-summary-sha256",
            summary_sha,
            "--output",
            str(output),
        ]
        self.assertEqual(pair_report.main(args), 2)
        original = output.read_bytes()
        self.assertEqual(pair_report.main(args), 3)
        self.assertEqual(output.read_bytes(), original)

    def test_pair_report_rejects_rehashed_forged_summary(self):
        self.run_pair()
        root = self.root / "pair"
        plan_sha = hashlib.sha256((root / "pair-plan.json").read_bytes()).hexdigest()
        path = root / "pair-summary.json"
        summary = json.loads(path.read_text())
        summary["decision"] = "diagnostic_only_further_review"
        path.write_text(json.dumps(summary))
        summary_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        with self.assertRaisesRegex(archive.ArchiveError, "pair_summary_mismatch"):
            pair_report.audit(root, plan_sha, summary_sha)

    def test_pair_report_refuses_modified_plan_even_when_rehashed(self):
        self.run_pair()
        root = self.root / "pair"
        plan_path = root / "pair-plan.json"
        plan = json.loads(plan_path.read_text())
        plan["profiles"]["baseline"]["fee_bps"] += 1
        plan_path.write_text(json.dumps(plan))
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        summary_path = root / "pair-summary.json"
        summary = json.loads(summary_path.read_text())
        summary["pair_plan_sha256"] = plan_sha
        summary_path.write_text(json.dumps(summary))
        summary_sha = hashlib.sha256(summary_path.read_bytes()).hexdigest()
        with self.assertRaisesRegex(archive.ArchiveError, "pair_cost_plan_mismatch"):
            pair_report.audit(root, plan_sha, summary_sha)

    def test_pair_preflight_refuses_invalid_policy_before_output(self):
        self.policy_sha = "0" * 64
        with self.assertRaisesRegex(archive.ArchiveError, "review_digest_mismatch"):
            self.run_pair()
        self.assertEqual(self.seen, [])
        self.assertFalse((self.root / "pair").exists())

    def test_wrong_date_or_template_never_produces_complete_summary(self):
        def bad(binary, directory, *, start):
            value = self.run_window(binary, directory, start=start)
            value["holdout_date"] = "2025-03-01"
            return value

        with self.assertRaises(archive.ArchiveError):
            self.run_suite(bad)
        self.assertEqual(len(self.seen), 1)
        self.assertFalse((self.output / "suite-summary.json").exists())

    def test_changed_binary_after_first_study_stops_without_publishing(self):
        def changed(binary, directory, *, start):
            value = self.run_window(binary, directory, start=start)
            binary.write_bytes(b"different-binary")
            return value

        with self.assertRaises(archive.ArchiveError):
            self.run_suite(changed)
        self.assertEqual(len(self.seen), 1)
        self.assertFalse((self.output / "suite-summary.json").exists())

    def test_binary_size_refusal_happens_before_any_data_request(self):
        with patch.object(suite, "MAX_BINARY_BYTES", 1):
            with self.assertRaises(archive.ArchiveError) as caught:
                self.run_suite()
        self.assertEqual(caught.exception.reason, "research_binary_size")
        self.assertEqual(self.seen, [])
        self.assertFalse(self.output.exists())

    def test_wrong_policy_digest_and_existing_output_refuse_before_research(self):
        self.policy_sha = "0" * 64
        with self.assertRaises(archive.ArchiveError):
            self.run_suite()
        self.assertFalse(self.output.exists())
        self.output.mkdir()
        with self.assertRaises(archive.ArchiveError):
            self.run_suite()
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
