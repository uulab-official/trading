"""Exploratory hypothesis setup checks; no network."""

import hashlib
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_breakout_research as breakout
from tools import binance_public_archive as archive
from tools import binance_public_research_trial as study
from tools import paper_research_review as gate

POLICY = ROOT / "apps/server/config/paper_research_review_example.json"
FIXTURE = ROOT / "apps/server/tests/fixtures/public_study_20261130.json"


class BreakoutResearchTests(unittest.TestCase):
    def test_candidate_only_extends_a_fresh_baseline(self):
        original = archive.canonical(study.TEMPLATE)
        candidate = breakout.template()
        self.assertEqual(candidate["strategies"][:-1], study.TEMPLATE["strategies"])
        self.assertEqual(candidate["strategies"][-1]["strategy"]["kind"], "donchian_breakout")
        candidate["execution"]["fee_bps"] = 99
        self.assertEqual(archive.canonical(study.TEMPLATE), original)
        end = study.EXTENDED_STARTS[-1] + timedelta(days=28)
        self.assertEqual(breakout.START, end)

    def test_followup_windows_are_fixed_and_nonoverlapping(self):
        starts = breakout.FOLLOWUP_STARTS
        self.assertEqual(starts[0], breakout.START + timedelta(days=28))
        self.assertEqual(len(starts), 3)
        self.assertEqual(starts[1] - starts[0], timedelta(days=28))
        self.assertEqual(starts[2] - starts[1], timedelta(days=28))

    def test_followup_retains_all_windows_and_refuses_mismatches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "fixture"
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)
            output = root / "suite"
            sha = hashlib.sha256(POLICY.read_bytes()).hexdigest()
            seen = []

            def runner(binary_path, directory, policy_path, policy_sha, *, start):
                self.assertEqual(binary_path, binary)
                self.assertEqual(policy_sha, sha)
                self.assertTrue((directory.parent / "suite-plan.json").is_file())
                seen.append(start)
                value = json.loads(FIXTURE.read_text())
                value.update(
                    development_days=21,
                    development_bars=504,
                    holdout_date=(start + timedelta(days=21)).isoformat(),
                    holdout_days=7,
                    holdout_bars=168,
                    total_bars=672,
                    template_sha256=hashlib.sha256(
                        archive.canonical(breakout.template()).encode("ascii")
                    ).hexdigest(),
                    plan_file_sha256=f"{len(seen):064x}",
                )
                result = {
                    "mode": "exploratory_channel_paper_result",
                    "live_orders_enabled": False,
                    "safe_to_submit": False,
                    "operational_approval": False,
                    "training_candidates": [
                        {"id": row["id"]} for row in breakout.template()["strategies"]
                    ],
                    "summary": value,
                    "review": gate.review(gate.read_pinned(policy_path, policy_sha), [value]),
                }
                directory.mkdir()
                study.publish(directory / "summary.json", value)
                study.publish(directory / "result.json", result)
                return result

            result = breakout.run_followup(binary, output, POLICY, sha, study_runner=runner)
            self.assertEqual(seen, list(breakout.FOLLOWUP_STARTS))
            self.assertEqual(result["total_bars"], 2016)
            self.assertEqual(result["review"]["studies"], 3)
            self.assertEqual(result["review"]["decision"], "blocked")
            self.assertFalse(result["safe_to_submit"])
            self.assertFalse(result["statistical_independence_proven"])

            def tampered(*args, **kwargs):
                value = runner(*args, **kwargs)
                value["safe_to_submit"] = True
                return value

            bad = root / "bad"
            with self.assertRaises(archive.ArchiveError):
                breakout.run_followup(binary, bad, POLICY, sha, study_runner=tampered)
            self.assertFalse((bad / "suite-summary.json").exists())

    def test_bad_policy_digest_refuses_before_any_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "fixture"
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)
            download = Mock()
            with self.assertRaises(archive.ArchiveError):
                breakout.run(binary, root / "out", POLICY, "0" * 64, downloader=download)
            download.assert_not_called()
            self.assertFalse((root / "out").exists())

    def test_plan_and_template_are_persisted_before_first_download(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "fixture"
            binary.write_bytes(b"fixture")
            binary.chmod(0o700)
            output = root / "out"

            def refuse(*args, **kwargs):
                self.assertTrue((output / "experiment.json").is_file())
                self.assertTrue((output / "template.json").is_file())
                self.assertFalse((output / "result.json").exists())
                raise archive.ArchiveError("fixture_stop")

            sha = hashlib.sha256(POLICY.read_bytes()).hexdigest()
            with self.assertRaisesRegex(archive.ArchiveError, "fixture_stop"):
                breakout.run(binary, output, POLICY, sha, downloader=refuse)


if __name__ == "__main__":
    unittest.main()
