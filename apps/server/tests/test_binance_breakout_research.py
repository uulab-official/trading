"""Exploratory hypothesis setup checks; no network."""

import hashlib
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

POLICY = ROOT / "apps/server/config/paper_research_review_example.json"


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
