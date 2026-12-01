"""Network-free configuration export and manual-start launchd safety checks."""

import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_launchd as launchd
from tools import binance_public_archive as archive


class LaunchdTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.accounts = self.root / "accounts"
        self.backups = self.root / "backups"
        self.checkpoints = self.root / "checkpoints"
        self.logs = self.root / "logs"
        for directory in (self.accounts, self.backups, self.checkpoints, self.logs):
            directory.mkdir(mode=0o700)
        self.start = 1_800_000_000_000
        self.path = self.root / "archive.sqlite"
        archive.create(self.path, "BTCUSDT", "1m", self.start)
        self.binary = self.root / "binary"
        self.binary.write_bytes(b"fixture")
        self.binary.chmod(0o700)
        self.template = self.root / "template.json"
        self.template.write_text(
            json.dumps(
                {
                    "version": 1,
                    "timeframe": "1m",
                    "warmup_bars": 2,
                    "market": {"base_asset": "BTC"},
                    "account": {"quote_asset": "USDT"},
                    "strategies": [{"id": "ma"}],
                    "bars": [],
                }
            )
        )
        self.evidence = self.root / "evidence.sqlite"
        self.evidence.touch(mode=0o600)
        self.session = supervisor.make_session(
            self.path, self.accounts, self.binary, self.template, self.start, 3, partitioned=True
        )
        self.state = {"last_report": {}, "status": "paper_current"}
        self.prior = {"last_sample_ms": None, "historical_sampled_window_complete": False}

    def config(self):
        with (
            patch.object(supervisor, "read_state", return_value=self.state),
            patch.object(launchd.pilot, "latest_anchor", return_value=self.prior) as audit,
            patch.object(archive, "sync_once") as sync,
        ):
            result = launchd.build_config(
                self.session,
                self.template,
                self.evidence,
                self.backups,
                self.checkpoints,
                self.logs,
            )
        audit.assert_called_once()
        sync.assert_not_called()
        return result

    def test_export_is_resume_only_manual_start_and_private(self):
        config = self.config()
        self.assertFalse(config["RunAtLoad"])
        self.assertFalse(config["KeepAlive"])
        self.assertEqual(config["Umask"], 0o077)
        args = config["ProgramArguments"]
        self.assertIn("--allow-public-collection", args)
        self.assertIn("--partitioned", args)
        self.assertIn("--loop", args)
        self.assertNotIn("--initialize", args)
        self.assertNotIn("--begin-evidence", args)
        output = self.root / "pilot.plist"
        launchd.publish(output, config)
        self.assertEqual(plistlib.loads(output.read_bytes()), config)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            launchd.publish(output, {"RunAtLoad": True})
        self.assertEqual(plistlib.loads(output.read_bytes()), config)

    def test_refuses_existing_logs_and_nonprivate_directory(self):
        config = self.config()
        Path(config["StandardOutPath"]).touch()
        with self.assertRaises(ValueError):
            self.config()
        Path(config["StandardOutPath"]).unlink()
        self.logs.chmod(0o755)
        with self.assertRaises(ValueError):
            self.config()

    def test_refuses_completed_pilot_without_launching_or_exporting(self):
        self.prior["historical_sampled_window_complete"] = True
        with self.assertRaisesRegex(ValueError, "pilot_window_already_complete"):
            self.config()

    def test_refuses_stop_and_uninitialized_state(self):
        self.session.stop_path.touch()
        with self.assertRaises(ValueError):
            self.config()
        self.session.stop_path.unlink()
        self.state["last_report"] = None
        with self.assertRaises(ValueError):
            self.config()


if __name__ == "__main__":
    unittest.main()
