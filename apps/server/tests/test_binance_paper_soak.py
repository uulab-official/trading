"""Synthetic clock and local SQLite evidence tests; no market or broker request."""

import copy
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_evidence_archive as retained
from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_public_archive as archive

STEP = 900_000
START = STEP * 2_000_000


class SoakTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        accounts = root / "accounts"
        accounts.mkdir()
        binary = root / "binary"
        binary.write_bytes(b"fixture")
        self.session = SimpleNamespace(
            directory=accounts,
            archive_path=root / "archive.sqlite",
            binary=binary,
            state_path=root / "status.json",
            stop_path=root / "STOP",
            lock_path=root / "owner",
            identity={"fixture": "not-real-market"},
            start_ms=START,
            template={"timeframe": "15m", "strategies": [{"id": "ma"}]},
        )
        self.path = root / "evidence.sqlite"
        self.now = START + 10 * STEP + archive.CLOSE_GRACE_MS
        self.force_status = "reported_current"
        self.bar_limit = 2048
        self.event_limit = 16384
        self.deep_requests = []

    def clock(self):
        return self.now

    def collect(self, session, *, clock, max_age_ms, deep_audit):
        self.assertEqual(session, self.session)
        self.deep_requests.append(deep_audit)
        step = archive.INTERVALS[session.template["timeframe"]]
        count = (self.now - START - archive.CLOSE_GRACE_MS) // step
        head = f"{count:064x}"
        return {
            "live_orders_enabled": False,
            "status": self.force_status,
            "verification": soak.DEEP if deep_audit else soak.HEAD_MATCH,
            "input_bar_count": count,
            "max_bar_count": self.bar_limit,
            "archive": {
                "capture_current": True,
                "head_sha256": head,
                "interval": session.template["timeframe"],
                "last_open_ms": START + (count - 1) * step,
                "last_success_ms": self.now,
            },
            "supervisor": {"status": "paper_current", "last_success_ms": self.now},
            "report_archive_head": head,
            "session_sha256": "a" * 64,
            "strategies": [
                {
                    "id": "ma",
                    "events": 3 * count,
                    "event_limit": self.event_limit,
                    "checkpoint_sha256": f"{3 * count:064x}",
                }
            ],
        }

    def init(self):
        return soak.create(self.session, self.path, collector=self.collect, clock=self.clock)

    def sample(self, collector=None):
        return soak.sample(
            self.session, self.path, collector=collector or self.collect, clock=self.clock
        )

    def retained_fixture(self):
        self.init()
        root = self.path.parent
        archive.create(self.session.archive_path, "DEMOUSDT", "15m", START)
        checkpoints = root / "checkpoints"
        checkpoints.mkdir()
        anchors = pilot.anchor_directory(self.session, checkpoints)
        anchors.mkdir()
        genesis = soak.report(self.session, self.path, clock=self.clock)
        first = self.sample()
        self.now += 300_000
        second = self.sample()
        for row in (genesis, first, second):
            recovery.publish_json_exclusive(
                pilot.anchor_path(anchors, row["samples"]), pilot.anchor_record(self.session, row)
            )
        return checkpoints, anchors, second["head_sha256"]

    def test_retained_archive_preserves_wal_and_receipts_and_is_portable(self):
        checkpoints, anchors, head = self.retained_fixture()
        destination = self.path.parent / "retained"
        with archive.connection(self.path, readonly=True) as db:
            db.execute("BEGIN")
            db.execute("SELECT COUNT(*) FROM soak_samples").fetchone()
            digest = retained.capture(
                self.session, self.path, checkpoints, destination, head, clock=self.clock
            )
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
        self.assertEqual(
            (destination / "receipts" / "sample-000001.json").read_bytes(),
            pilot.anchor_path(anchors, 1).read_bytes(),
        )
        self.assertEqual(
            (destination / "evidence.sqlite").stat().st_mode & 0o777,
            0o600,
        )
        relocated = self.path.parent / "relocated"
        shutil.copytree(destination, relocated)
        self.session.binary.unlink()
        self.path.unlink()
        result = retained.verify(relocated, digest, head, clock=self.clock)
        self.assertEqual(result["samples"], 2)
        self.assertTrue(result["receipt_sequence_verified"])
        self.assertFalse(result["active_session_restore_supported"])
        self.assertFalse(result["current_health_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_retained_archive_rejects_wrong_head_existing_path_and_active_owner(self):
        checkpoints, _, head = self.retained_fixture()
        destination = self.path.parent / "retained"
        with self.assertRaisesRegex(supervisor.SupervisorError, "external_evidence_head_mismatch"):
            retained.capture(
                self.session, self.path, checkpoints, destination, "0" * 64, clock=self.clock
            )
        self.assertFalse(destination.exists())
        with supervisor.owner(self.session):
            with self.assertRaisesRegex(supervisor.SupervisorError, "forward_owner_active"):
                retained.capture(
                    self.session, self.path, checkpoints, destination, head, clock=self.clock
                )
        self.assertFalse(destination.exists())
        for path in (checkpoints / "child", Path(str(self.session.archive_path) + ".STOP")):
            with self.assertRaisesRegex(
                supervisor.SupervisorError, "evidence_archive_path_overlap"
            ):
                retained.capture(self.session, self.path, checkpoints, path, head, clock=self.clock)
            self.assertFalse(path.exists())
        digest = retained.capture(
            self.session, self.path, checkpoints, destination, head, clock=self.clock
        )
        with self.assertRaisesRegex(
            supervisor.SupervisorError, "evidence_archive_destination_exists"
        ):
            retained.capture(
                self.session, self.path, checkpoints, destination, head, clock=self.clock
            )
        self.assertEqual(retained.verify(destination, digest, head, clock=self.clock)["samples"], 2)

    def test_retained_archive_detects_missing_extra_and_modified_receipts(self):
        checkpoints, _, head = self.retained_fixture()
        destination = self.path.parent / "retained"
        digest = retained.capture(
            self.session, self.path, checkpoints, destination, head, clock=self.clock
        )
        path = destination / "receipts" / "sample-000001.json"
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaisesRegex(supervisor.SupervisorError, "archived_receipt_digest_mismatch"):
            retained.verify(destination, digest, head, clock=self.clock)
        path.unlink()
        with self.assertRaisesRegex(supervisor.SupervisorError, "archive_receipt_count_mismatch"):
            retained.verify(destination, digest, head, clock=self.clock)
        path.write_bytes(original)
        (destination / "extra").touch()
        with self.assertRaisesRegex(
            supervisor.SupervisorError, "incomplete_or_unexpected_archive_members"
        ):
            retained.verify(destination, digest, head, clock=self.clock)

    def test_retained_archive_detects_tampered_database_and_sidecar(self):
        checkpoints, _, head = self.retained_fixture()
        destination = self.path.parent / "retained"
        digest = retained.capture(
            self.session, self.path, checkpoints, destination, head, clock=self.clock
        )
        database = destination / "evidence.sqlite"
        original = database.read_bytes()
        database.write_bytes(original + b"changed")
        with self.assertRaisesRegex(
            supervisor.SupervisorError, "archived_database_digest_mismatch"
        ):
            retained.verify(destination, digest, head, clock=self.clock)
        database.write_bytes(original)
        sidecar = destination / "evidence.sqlite-wal"
        sidecar.touch()
        with self.assertRaisesRegex(
            supervisor.SupervisorError, "incomplete_or_unexpected_archive_members"
        ):
            retained.verify(destination, digest, head, clock=self.clock)
        sidecar.unlink()
        self.assertEqual(retained.verify(destination, digest, head, clock=self.clock)["samples"], 2)

    def test_retained_archive_rejects_receipt_change_during_replay(self):
        checkpoints, _, head = self.retained_fixture()
        destination = self.path.parent / "retained"
        digest = retained.capture(
            self.session, self.path, checkpoints, destination, head, clock=self.clock
        )
        target = destination / "receipts" / "sample-000001.json"
        original = target.read_bytes()
        actual = retained.audit_snapshot

        def change_after_audit(*args, **kwargs):
            result = actual(*args, **kwargs)
            target.write_bytes(original + b" ")
            return result

        with (
            patch.object(retained, "audit_snapshot", side_effect=change_after_audit),
            self.assertRaisesRegex(
                supervisor.SupervisorError, "archive_changed_during_verification"
            ),
        ):
            retained.verify(destination, digest, head, clock=self.clock)

    def test_archived_json_refuses_links_oversize_and_duplicate_keys(self):
        root = self.path.parent
        path = root / "bounded.json"
        path.write_bytes(b'{"a":1}')
        value, info = retained.read_small_json(path)
        self.assertEqual(value, {"a": 1})
        self.assertEqual(info, recovery.sha_file(path, retained.MAX_RECEIPT))
        alias = root / "alias.json"
        alias.symlink_to(path)
        with self.assertRaises(OSError):
            retained.read_small_json(alias)
        alias.unlink()
        os.link(path, alias)
        with self.assertRaisesRegex(supervisor.SupervisorError, "unsafe_archived_json_file"):
            retained.read_small_json(path)
        alias.unlink()
        path.write_bytes(b" " * (retained.MAX_RECEIPT + 1))
        with self.assertRaisesRegex(supervisor.SupervisorError, "unsafe_archived_json_file"):
            retained.read_small_json(path)
        path.write_bytes(b'{"a":1,"a":2}')
        with self.assertRaises(ValueError):
            retained.read_small_json(path)

    def test_retained_archive_refuses_unanchored_sample_and_partial_destination(self):
        checkpoints, anchors, head = self.retained_fixture()
        self.now += 300_000
        current = self.sample()
        destination = self.path.parent / "retained"
        with self.assertRaises(supervisor.SupervisorError):
            retained.capture(
                self.session, self.path, checkpoints, destination, head, clock=self.clock
            )
        self.assertFalse(destination.exists())
        recovery.publish_json_exclusive(
            pilot.anchor_path(anchors, current["samples"]),
            pilot.anchor_record(self.session, current),
        )
        with (
            patch.object(retained, "snapshot_database", side_effect=OSError("fixture failure")),
            self.assertRaises(OSError),
        ):
            retained.capture(
                self.session,
                self.path,
                checkpoints,
                destination,
                current["head_sha256"],
                clock=self.clock,
            )
        self.assertTrue(destination.is_dir())
        self.assertFalse((destination / "MANIFEST.json").exists())
        with self.assertRaises(supervisor.SupervisorError):
            retained.verify(destination, "0" * 64, current["head_sha256"], clock=self.clock)

    def test_capacity_plan_refuses_one_minute_pilot_without_changing_configuration(self):
        self.assertTrue(
            soak.capacity_plan(self.session, collector=self.collect, clock=self.clock)[
                "eligible_for_sample_collection"
            ]
        )
        self.session.template["timeframe"] = "1m"
        plan = soak.capacity_plan(self.session, collector=self.collect, clock=self.clock)
        self.assertIn("insufficient_bar_capacity", plan["reasons"])
        self.assertIn("insufficient_conservative_event_capacity", plan["reasons"])
        self.assertFalse(self.path.exists())

    def test_expanded_capacity_accepts_fourteen_day_minute_pilot(self):
        self.session.template["timeframe"] = "1m"
        self.bar_limit = archive.MAX_FORWARD_BARS
        self.event_limit = supervisor.MAX_EVENT_COUNT
        plan = soak.capacity_plan(self.session, collector=self.collect, clock=self.clock)
        self.assertTrue(plan["eligible_for_sample_collection"])
        self.assertEqual(plan["additional_bars_budget"], 20_161)
        self.assertEqual(plan["additional_event_budget_per_account"], 141_127)
        self.assertFalse(self.path.exists())

    def test_sample_and_external_checkpoint_are_durable_and_non_overwriting(self):
        self.init()
        first = self.sample()
        self.assertEqual(first["deep_audits"], 1)
        self.assertFalse(first["sampled_window_complete"])
        self.now += 300_000
        second = self.sample()
        self.assertEqual(second["samples"], 2)
        self.assertEqual(second["deep_audits"], 1)
        self.assertNotEqual(first["head_sha256"], second["head_sha256"])
        report = soak.report(
            self.session, self.path, expected_head=second["head_sha256"], clock=self.clock
        )
        self.assertTrue(report["independent_head_verified"])
        self.assertFalse(report["safe_to_submit"])
        with self.assertRaises(supervisor.SupervisorError):
            soak.report(
                self.session, self.path, expected_head=first["head_sha256"], clock=self.clock
            )
        with self.assertRaises(FileExistsError):
            self.init()

    def test_all_external_receipts_and_genesis_must_match(self):
        self.init()
        genesis = soak.report(self.session, self.path, clock=self.clock)["head_sha256"]
        first = self.sample()["head_sha256"]
        self.now += 300_000
        second = self.sample()["head_sha256"]
        heads = [genesis, first, second]
        result = soak.report(self.session, self.path, expected_heads=heads, clock=self.clock)
        self.assertTrue(result["independent_head_verified"])
        for invalid in ([genesis, second], ["f" * 64, first, second], [genesis, "f" * 64, second]):
            with self.assertRaises(supervisor.SupervisorError):
                soak.report(self.session, self.path, expected_heads=invalid, clock=self.clock)

    def test_sample_checks_retained_head_inside_write_transaction(self):
        self.init()
        genesis = soak.report(self.session, self.path, clock=self.clock)["head_sha256"]
        first = self.sample()["head_sha256"]
        self.now += 300_000
        calls = len(self.deep_requests)
        with self.assertRaisesRegex(supervisor.SupervisorError, "external_soak_head_mismatch"):
            soak.sample(
                self.session,
                self.path,
                collector=self.collect,
                clock=self.clock,
                expected_head=genesis,
            )
        self.assertEqual(len(self.deep_requests), calls)
        report = soak.report(self.session, self.path, expected_head=first, clock=self.clock)
        self.assertEqual(report["samples"], 1)

    def test_failure_and_gap_reset_coverage_and_force_next_deep_audit(self):
        self.init()
        self.sample()
        self.now += 300_000
        self.force_status = "archive_not_current"
        failed = self.sample()
        self.assertEqual(failed["unhealthy_samples"], 1)
        self.assertEqual(failed["healthy_streak_ms"], 0)
        self.force_status = "risk_blocked"
        self.now += 300_000
        recovered = self.sample()
        self.assertEqual(recovered["risk_blocked_samples"], 1)
        self.assertEqual(recovered["deep_audits"], 2)
        self.now += soak.MAX_GAP_MS + 1
        gap = self.sample()
        self.assertEqual(gap["sampling_gaps"], 1)
        self.assertEqual(gap["healthy_streak_ms"], 0)
        self.assertEqual(gap["deep_audits"], 3)

    def test_forked_head_is_recorded_as_unhealthy_and_binary_change_refuses(self):
        self.init()
        first = self.sample()
        self.now += 300_000

        def fork(*args, **kwargs):
            data = self.collect(*args, **kwargs)
            data["archive"]["head_sha256"] = "e" * 64
            data["report_archive_head"] = "e" * 64
            return data

        result = self.sample(collector=fork)
        self.assertEqual(result["last_status"], "history_regressed")
        self.assertNotEqual(first["head_sha256"], result["head_sha256"])
        self.session.binary.write_bytes(b"changed")
        with self.assertRaises(supervisor.SupervisorError):
            self.sample()

    def test_account_head_cannot_advance_without_a_new_bar(self):
        self.init()
        self.sample()
        self.now += 300_000

        def changed(*args, **kwargs):
            data = self.collect(*args, **kwargs)
            data["strategies"][0]["events"] += 1
            data["strategies"][0]["checkpoint_sha256"] = "f" * 64
            return data

        self.assertEqual(self.sample(collector=changed)["last_status"], "history_regressed")

    def test_tampered_journal_and_regressing_time_are_refused(self):
        self.init()
        self.sample()
        self.now -= 1000
        with self.assertRaises(supervisor.SupervisorError):
            self.sample()
        self.now += 2000
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE soak_samples SET hash=? WHERE seq=1", ("0" * 64,))
        with self.assertRaises(supervisor.SupervisorError):
            soak.report(self.session, self.path, clock=self.clock)
        with self.assertRaises(supervisor.SupervisorError):
            self.sample()

    def test_full_sampled_window_requires_elapsed_duration_and_periodic_deep_audits(self):
        cfg = soak.configuration(self.session)
        coverage = soak.Coverage()
        initial = self.now
        for _ in range(soak.DURATION_MS // 300_000 + 1):
            deep = coverage.deep_due(self.now)
            data = self.collect(
                self.session, clock=self.clock, max_age_ms=soak.MAX_AGE_MS, deep_audit=deep
            )
            observed = soak.normalize(cfg, data, self.now, self.now, deep)
            coverage.add(observed)
            self.now += 300_000
        report = coverage.report(self.now)
        self.assertEqual(report["healthy_streak_ms"], soak.DURATION_MS)
        self.assertTrue(report["sampled_window_complete"])
        self.assertFalse(report["continuous_uptime_proven"])
        self.assertFalse(report["actual_exchange_authentication_verified"])
        self.assertFalse(report["safe_to_submit"])
        window = report["first_qualifying_window"]
        self.assertTrue(report["historical_sampled_window_complete"])
        self.assertEqual(window["started_ms"], initial)
        self.assertEqual(window["elapsed_ms"], soak.DURATION_MS)
        self.assertEqual(window["qualifying_sample_number"], coverage.count)
        stale = coverage.report(self.now + soak.MAX_GAP_MS)
        self.assertFalse(stale["sampled_window_complete"])
        self.assertTrue(stale["historical_sampled_window_complete"])
        self.assertEqual(stale["first_qualifying_window"], window)
        future = coverage.report(window["qualified_ms"] - 1)
        self.assertFalse(future["historical_sampled_window_complete"])
        self.assertIsNone(future["first_qualifying_window"])
        self.assertEqual(coverage.streak_start_ms, initial)
        self.now += 300_000
        failure = soak.failure_sample(self.now, self.now, True, "observer_refused")
        coverage.add(failure)
        after = coverage.report(self.now)
        self.assertFalse(after["sampled_window_complete"])
        self.assertTrue(after["historical_sampled_window_complete"])
        self.assertEqual(after["first_qualifying_window"], window)
        self.assertFalse(after["safe_to_submit"])

    def test_incomplete_sample_history_never_has_a_qualifying_window(self):
        self.init()
        first = self.sample()
        self.assertFalse(first["historical_sampled_window_complete"])
        self.assertIsNone(first["first_qualifying_window"])
        self.now += soak.DURATION_MS
        later = self.sample()
        self.assertFalse(later["sampled_window_complete"])
        self.assertFalse(later["historical_sampled_window_complete"])
        self.assertIsNone(later["first_qualifying_window"])
        self.assertEqual(later["sampling_gaps"], 1)

    def test_requested_deep_audit_cannot_be_replaced_with_head_only_evidence(self):
        self.init()

        def shallow(*args, **kwargs):
            data = copy.deepcopy(self.collect(*args, **kwargs))
            data["verification"] = soak.HEAD_MATCH
            return data

        self.assertEqual(self.sample(collector=shallow)["last_status"], "observer_refused")


if __name__ == "__main__":
    unittest.main()
