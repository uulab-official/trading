"""Offline tests for exclusive local paper workspace preparation."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_pilot as pilot
from tools import binance_paper_workspace as workspace
from tools import binance_public_archive as archive

STEP = 3_600_000
START = STEP * 500_000


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.target = self.root / "new-workspace"
        self.backups = self.root / "backups"
        self.checkpoints = self.root / "checkpoints"
        for directory in (self.backups, self.checkpoints):
            directory.mkdir(mode=0o700)
        self.template = self.root / "reviewed.json"
        self.template.write_text(
            json.dumps(
                {
                    "version": 1,
                    "timeframe": "1h",
                    "warmup_bars": 24,
                    "market": {"base_asset": "DEMO"},
                    "account": {"quote_asset": "USDT"},
                    "strategies": [{"id": "ma"}, {"id": "rsi"}],
                    "bars": [],
                }
            ),
            encoding="utf-8",
        )
        self.binary = self.root / "reviewed-binary"
        self.binary.write_bytes(b"Non-executable fixture content")
        self.binary.chmod(0o700)
        self.now = START + 48 * STEP + archive.CLOSE_GRACE_MS

    @staticmethod
    def sha(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def prepare(self, **overrides):
        options = {
            "destination": self.target,
            "template": self.template,
            "expected_template": self.sha(self.template),
            "binary": self.binary,
            "expected_binary": self.sha(self.binary),
            "backup_dir": self.backups,
            "checkpoint_dir": self.checkpoints,
            "start_ms": START,
            "storage": "partitioned",
            "clock": lambda: self.now,
        }
        options.update(overrides)
        return workspace.prepare(**options)

    def test_workspace_is_private_empty_and_never_starts_processes(self):
        with (
            patch.object(archive, "public_get") as fetch,
            patch.object(pilot, "run") as run,
            patch.object(supervisor, "invoke_paper_binary") as invoke,
        ):
            result = self.prepare()
        fetch.assert_not_called()
        run.assert_not_called()
        invoke.assert_not_called()
        self.assertEqual(result["mode"], "local_paper_workspace_prepared")
        self.assertEqual(result["symbol"], "DEMOUSDT")
        self.assertEqual(result["capacity_plan"]["initial_bars"], 48)
        self.assertEqual(result["capacity_plan"]["additional_bars_budget"], 337)
        self.assertEqual(
            json.loads((self.target / workspace.MANIFEST).read_text(encoding="utf-8")), result
        )
        self.assertEqual((self.target / "template.json").read_bytes(), self.template.read_bytes())
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.target / workspace.MANIFEST).stat().st_mode & 0o777, 0o600)
        self.assertEqual(list((self.target / "accounts").iterdir()), [])
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(list(self.checkpoints.iterdir()), [])
        self.assertFalse((self.target / "pilot.sqlite").exists())
        state = archive.status(self.target / "archive.sqlite", clock=lambda: self.now)
        self.assertEqual(state["count"], 0)
        self.assertEqual(state["head_sha256"], result["archive_genesis_sha256"])
        self.assertIn("--preflight", result["preflight_argv"])
        self.assertIn("--partitioned", result["preflight_argv"])
        self.assertNotIn("--allow-public-collection", result["preflight_argv"])
        for flag in (
            "retention_failure_domains_verified",
            "storage_headroom_verified",
            "strategy_economic_validation_performed",
            "market_request_performed",
            "worker_started",
            "startup_authorized",
            "live_orders_enabled",
            "safe_to_submit",
        ):
            self.assertIs(result[flag], False)

    def test_exact_input_digest_and_existing_destination_refuse_without_writes(self):
        for overrides in (
            {"expected_template": "0" * 64},
            {"expected_binary": "0" * 64},
            {"start_ms": START + 1},
            {"start_ms": START + 48 * STEP},
            {"checkpoint_dir": self.backups},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    self.prepare(**overrides)
                self.assertFalse(self.target.exists())
        self.target.mkdir()
        saved = self.target / "keep"
        saved.write_bytes(b"existing")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(saved.read_bytes(), b"existing")
        self.assertFalse((self.target / workspace.MANIFEST).exists())

    def test_nonempty_template_and_unprivate_retention_refused(self):
        original = self.template.read_bytes()
        template = json.loads(original)
        template["bars"] = [{}]
        self.template.write_text(json.dumps(template), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "workspace_requires_empty_template"):
            self.prepare()
        self.template.write_bytes(original)
        self.backups.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "workspace_retention_directory_must_be_private"):
            self.prepare()
        self.assertFalse(self.target.exists())

    def test_partial_preflight_failure_preserves_unpublished_workspace(self):
        with (
            patch.object(pilot, "preflight", side_effect=supervisor.SupervisorError("fixture")),
            self.assertRaisesRegex(supervisor.SupervisorError, "fixture"),
        ):
            self.prepare()
        self.assertTrue(self.target.is_dir())
        self.assertTrue((self.target / "archive.sqlite").is_file())
        self.assertFalse((self.target / workspace.MANIFEST).exists())
        with self.assertRaisesRegex(ValueError, "workspace_destination_exists"):
            self.prepare()


if __name__ == "__main__":
    unittest.main()
