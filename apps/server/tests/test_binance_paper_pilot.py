"""Local coordinator regressions with real SQLite archive and mocked observation."""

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
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_public_archive as archive


class PilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.accounts = self.root / "accounts"
        self.accounts.mkdir()
        self.backups = self.root / "backups"
        self.backups.mkdir()
        self.checkpoints = self.root / "checkpoints"
        self.checkpoints.mkdir()
        self.evidence = self.root / "pilot.sqlite"
        self.binary = self.root / "binary"
        self.binary.write_bytes(b"fixture")
        self.binary.chmod(0o700)
        self.start = 1_800_000_000_000
        self.now = self.start + 10 * 60_000 + archive.CLOSE_GRACE_MS
        self.path = self.root / "archive.sqlite"
        archive.create(self.path, "BTCUSDT", "1m", self.start)
        template = self.root / "template.json"
        template.write_text(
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
        self.session = supervisor.make_session(
            self.path, self.accounts, self.binary, template, self.start, 3, partitioned=True
        )

    def clock(self):
        return self.now

    def test_capacity_and_stop_checked_before_collection(self):
        self.assertEqual(
            pilot.initial_capacity(self.session, clock=self.clock)["additional_bars_budget"],
            20_161,
        )
        self.now += 65_536 * 60_000
        with self.assertRaises(supervisor.SupervisorError):
            pilot.initial_capacity(self.session, clock=self.clock)
        self.now = self.start + 10 * 60_000 + archive.CLOSE_GRACE_MS
        archive.reserve_file(Path(f"{self.path}.STOP"))
        with self.assertRaises(supervisor.SupervisorError):
            pilot.initial_capacity(self.session, clock=self.clock)

    def test_requires_explicit_initialization_and_never_overlaps_storage(self):
        with self.assertRaises(supervisor.SupervisorError):
            pilot.validate_paths(
                self.session, self.checkpoints / "evidence.sqlite", self.backups, self.checkpoints
            )
        paths = pilot.validate_paths(self.session, self.evidence, self.backups, self.checkpoints)
        with (
            patch.object(archive, "sync_once") as sync,
            self.assertRaises(supervisor.SupervisorError),
        ):
            pilot.run_locked(
                self.session,
                *paths,
                None,
                initialize=False,
                begin_evidence=False,
                loop=False,
                poll_seconds=300,
                clock=self.clock,
            )
        sync.assert_not_called()

    def test_preflight_is_read_only_and_does_not_start_collection(self):
        with (
            patch.object(archive, "sync_once") as sync,
            patch.object(supervisor, "IncrementalRunner") as runner,
            patch.object(recovery, "daily_backup_locked") as backup,
        ):
            result = pilot.preflight(
                self.session,
                self.evidence,
                self.backups,
                self.checkpoints,
                initialize=True,
                clock=self.clock,
            )
        sync.assert_not_called()
        runner.assert_not_called()
        backup.assert_not_called()
        self.assertTrue(result["configuration_checks_pass"])
        self.assertFalse(result["startup_authorized"])
        self.assertFalse(result["owner_locks_verified"])
        self.assertFalse(result["safe_to_submit"])
        self.assertEqual(result["start_mode"], "initialize")
        self.assertFalse(self.evidence.exists())
        self.assertFalse(self.session.state_path.exists())
        self.assertFalse(self.session.lock_path.exists())
        self.assertEqual(list(self.accounts.iterdir()), [])
        self.assertEqual(list(self.checkpoints.iterdir()), [])

    def test_preflight_refuses_reserved_paths_and_conflicting_start_flags(self):
        for evidence, flags in (
            (Path(f"{self.path}.STOP"), {"initialize": True}),
            (self.evidence, {"initialize": True, "begin_evidence": True}),
        ):
            with self.assertRaises(ValueError):
                pilot.preflight(
                    self.session,
                    evidence,
                    self.backups,
                    self.checkpoints,
                    clock=self.clock,
                    **flags,
                )
        Path(f"{self.evidence}-wal").touch()
        with self.assertRaises(ValueError):
            pilot.preflight(
                self.session,
                self.evidence,
                self.backups,
                self.checkpoints,
                initialize=True,
                clock=self.clock,
            )
        self.assertFalse(self.evidence.exists())

    def test_completed_or_future_evidence_refused_before_collection(self):
        self.evidence.touch()
        anchors = pilot.anchor_directory(self.session, self.checkpoints)
        anchors.mkdir()
        state = {"status": "paper_current", "last_report": {}}
        paths = pilot.validate_paths(self.session, self.evidence, self.backups, self.checkpoints)
        for report in (
            {"last_sample_ms": self.now, "historical_sampled_window_complete": True},
            {"last_sample_ms": self.now + 1, "historical_sampled_window_complete": False},
        ):
            with (
                self.subTest(report=report),
                patch.object(supervisor, "read_state", return_value=state),
                patch.object(pilot, "latest_anchor", return_value=report),
                patch.object(archive, "sync_once") as sync,
                patch.object(supervisor, "cycle") as cycle,
                self.assertRaises(supervisor.SupervisorError),
            ):
                pilot.run_locked(
                    self.session,
                    *paths,
                    None,
                    initialize=False,
                    begin_evidence=False,
                    loop=True,
                    poll_seconds=300,
                    clock=self.clock,
                )
            sync.assert_not_called()
            cycle.assert_not_called()

    def test_precycle_integrity_failure_latches_halted_before_collection(self):
        state = {"status": "paper_current", "last_report": {}}
        paths = pilot.validate_paths(self.session, self.evidence, self.backups, self.checkpoints)
        with (
            patch.object(pilot, "inspect_start", return_value=(state, None, None, {})),
            patch.object(pilot, "anchor_directory", return_value=self.root / "changed"),
            patch.object(supervisor, "read_state", return_value=state),
            patch.object(supervisor, "publish") as publish,
            patch.object(archive, "sync_once") as sync,
            self.assertRaises(supervisor.SupervisorError),
        ):
            pilot.run_locked(
                self.session,
                *paths,
                None,
                initialize=False,
                begin_evidence=True,
                loop=True,
                poll_seconds=300,
                clock=self.clock,
            )
        sync.assert_not_called()
        publish.assert_called_once_with(
            self.session, state, "halted", "pilot_precycle_refused", self.clock
        )

    def test_stop_after_startup_refuses_public_collection(self):
        state = {"status": "paper_current", "last_report": {}, "reason": None}
        halted = {**state, "status": "halted", "reason": "operator_stop"}
        paths = pilot.validate_paths(self.session, self.evidence, self.backups, self.checkpoints)
        self.session.stop_path.touch()
        with (
            patch.object(pilot, "inspect_start", return_value=(state, None, None, {})),
            patch.object(supervisor, "publish", return_value=halted) as publish,
            patch.object(archive, "sync_once") as sync,
        ):
            result = pilot.run_locked(
                self.session,
                *paths,
                None,
                initialize=False,
                begin_evidence=True,
                loop=True,
                poll_seconds=300,
                clock=self.clock,
            )
        sync.assert_not_called()
        publish.assert_called_once_with(self.session, state, "halted", "operator_stop", self.clock)
        self.assertEqual(result["paper_status"], "halted")
        self.assertEqual(result["archive_status"], "not_collected")
        self.assertFalse(result["safe_to_submit"])

    def test_anchor_requires_contiguous_receipts_and_exact_evidence_head(self):
        directory = pilot.anchor_directory(self.session, self.checkpoints)
        directory.mkdir()
        report = {"samples": 0, "head_sha256": "a" * 64}
        recovery.publish_json_exclusive(
            pilot.anchor_path(directory, 0), pilot.anchor_record(self.session, report)
        )
        with patch.object(soak, "report", return_value=report) as read:
            self.assertEqual(
                pilot.latest_anchor(self.session, self.evidence, directory, clock=self.clock),
                report,
            )
        self.assertEqual(read.call_args.kwargs["expected_head"], "a" * 64)
        self.assertEqual(read.call_args.kwargs["expected_heads"], ["a" * 64])
        recovery.publish_json_exclusive(
            pilot.anchor_path(directory, 2), pilot.anchor_record(self.session, report)
        )
        with self.assertRaises(supervisor.SupervisorError):
            pilot.latest_anchor(self.session, self.evidence, directory, clock=self.clock)

    def test_restart_reads_all_receipts_not_only_latest(self):
        directory = pilot.anchor_directory(self.session, self.checkpoints)
        directory.mkdir()
        first = {"samples": 0, "head_sha256": "a" * 64}
        second = {"samples": 1, "head_sha256": "b" * 64}
        for report in (first, second):
            recovery.publish_json_exclusive(
                pilot.anchor_path(directory, report["samples"]),
                pilot.anchor_record(self.session, report),
            )
        with patch.object(soak, "report", return_value=second) as read:
            self.assertEqual(pilot.latest_anchor(self.session, self.evidence, directory), second)
        self.assertEqual(read.call_args.kwargs["expected_heads"], ["a" * 64, "b" * 64])
        pilot.anchor_path(directory, 0).write_text("{}")
        with self.assertRaises(supervisor.SupervisorError):
            pilot.latest_anchor(self.session, self.evidence, directory)

    def test_new_sample_receipt_is_exclusive_and_pins_prior_head(self):
        directory = pilot.anchor_directory(self.session, self.checkpoints)
        directory.mkdir()
        prior = {"samples": 0, "head_sha256": "a" * 64}
        current = {"samples": 1, "head_sha256": "b" * 64}
        with (
            patch.object(soak, "report", return_value=prior) as read,
            patch.object(soak, "sample", return_value=current) as sample,
        ):
            self.assertEqual(
                pilot.sample_and_anchor(self.session, self.evidence, directory, prior),
                current,
            )
            with self.assertRaises(FileExistsError):
                pilot.sample_and_anchor(self.session, self.evidence, directory, prior)
        self.assertEqual(read.call_args.kwargs["expected_head"], "a" * 64)
        self.assertEqual(sample.call_args.kwargs["expected_head"], "a" * 64)
        self.assertEqual(
            json.loads(pilot.anchor_path(directory, 1).read_text()),
            pilot.anchor_record(self.session, current),
        )


if __name__ == "__main__":
    unittest.main()
