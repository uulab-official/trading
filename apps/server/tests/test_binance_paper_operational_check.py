"""Exercise the operator check with local SQLite and synthetic paper observations."""

import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_operational_check as health
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_public_archive as archive

STEP = 900_000
START = STEP * 2_000_000


class OperatorHealthTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        binary = root / "binary"
        binary.write_bytes(b"fixture")
        accounts = root / "accounts"
        self.backups = root / "backups"
        self.checkpoints = root / "checkpoints"
        for directory in (accounts, self.backups, self.checkpoints):
            directory.mkdir()
        self.session = SimpleNamespace(
            directory=accounts,
            archive_path=root / "archive.sqlite",
            binary=binary,
            state_path=root / "status.json",
            stop_path=root / "STOP",
            lock_path=root / "owner",
            identity={"fixture": "paper-only"},
            start_ms=START,
            template={"timeframe": "15m", "strategies": [{"id": "ma"}]},
        )
        self.evidence = root / "evidence.sqlite"
        self.now = START + 10 * STEP + archive.CLOSE_GRACE_MS
        archive.create(self.session.archive_path, "DEMOUSDT", "15m", START)
        self.assertEqual(
            archive.sync_once(self.session.archive_path, fetch=self.fetch, clock=self.clock),
            "caught_up",
        )
        state = archive.status(self.session.archive_path, clock=self.clock)
        self.data = {
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "status": "reported_current",
            "verification": soak.HEAD_MATCH,
            "session_sha256": "a" * 64,
            "report_archive_head": state["head_sha256"],
            "input_bar_count": 10,
            "max_bar_count": 2048,
            "archive": {
                "capture_current": True,
                "head_sha256": state["head_sha256"],
                "interval": "15m",
                "last_open_ms": state["last_open_ms"],
                "last_success_ms": state["last_success_ms"],
            },
            "supervisor": {"status": "paper_current", "last_success_ms": self.now},
            "strategies": [
                {
                    "id": "ma",
                    "events": 30,
                    "event_limit": 16384,
                    "checkpoint_sha256": "b" * 64,
                }
            ],
        }
        soak.create(self.session, self.evidence, collector=self.collect, clock=self.clock)
        self.anchors = pilot.anchor_directory(self.session, self.checkpoints)
        self.anchors.mkdir()
        genesis = soak.report(self.session, self.evidence, clock=self.clock)
        self.anchor(genesis)
        self.head = self.sample()["head_sha256"]
        day = self.now // 86_400_000
        name = f"paper-{'a' * 64}-{day}"
        self.bundle = self.backups / f"{name}.zip"
        self.receipt = self.checkpoints / f"{name}.json"
        # The operational check verifies the bundle bytes, not ZIP economics.
        self.bundle.write_bytes(b"synthetic opaque backup bytes")
        recovery.publish_json_exclusive(
            self.receipt,
            {
                "version": 1,
                "mode": "paper_daily_backup",
                "live_orders_enabled": False,
                "utc_day": day,
                "session_sha256": "a" * 64,
                "bundle_name": self.bundle.name,
                "bundle_sha256": recovery.sha_file(self.bundle, recovery.MAX_BUNDLE)["sha256"],
                "report_sha256": "c" * 64,
                "archive_head_sha256": state["head_sha256"],
            },
        )

    def fetch(self, route, params):
        if route == "time":
            return {"serverTime": self.now}
        rows = []
        for index in range(params["limit"]):
            stamp = params["startTime"] + index * STEP
            rows.append(
                [stamp, "10", "10", "10", "10", "1", stamp + STEP - 1, "0", 1, "0", "0", "0"]
            )
        return rows

    def clock(self):
        return self.now

    def collect(self, session, *, clock, max_age_ms, deep_audit=False):
        self.assertEqual(session, self.session)
        data = copy.deepcopy(self.data)
        if deep_audit:
            data["verification"] = soak.DEEP
        return data

    def anchor(self, report):
        recovery.publish_json_exclusive(
            pilot.anchor_path(self.anchors, report["samples"]),
            pilot.anchor_record(self.session, report),
        )

    def sample(self):
        result = soak.sample(self.session, self.evidence, collector=self.collect, clock=self.clock)
        self.anchor(result)
        return result

    def inspect(self, **kwargs):
        with patch.object(health.ops, "collect", side_effect=self.collect):
            return health.inspect(
                self.session,
                self.evidence,
                self.backups,
                self.checkpoints,
                clock=self.clock,
                **kwargs,
            )

    def test_matching_paper_state_receipts_and_backup_are_current(self):
        result = self.inspect(expected_head=self.head)
        self.assertEqual(result["status"], "reported_current")
        self.assertEqual(result["phase"], "complete")
        self.assertTrue(result["current_observation_verified"])
        self.assertTrue(result["evidence"]["external_head_matched"])
        self.assertTrue(result["backup"]["digest_matches_local_receipt"])
        self.assertFalse(result["backup"]["economic_replay_performed"])
        self.assertFalse(result["atomic_observation"])
        self.assertFalse(result["operator_attention_required"])
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(self.session.lock_path.exists())
        self.assertEqual(result["storage_policy_status"], "not_requested")
        self.assertIsNone(result["storage_headroom"])

    def storage_policy(self):
        path = self.session.archive_path.parent / "storage-policy.json"
        value = {
            "version": 1,
            "mode": "paper_storage_budget",
            "roles": {
                role: {"free_mib": 1, "free_inodes": 1} for role in health.storage_guard.ROLES
            },
        }
        recovery.write_json(path, value)
        digest = recovery.sha_file(path, health.storage_guard.MAX_POLICY_BYTES)["sha256"]
        return path, digest

    def test_requested_storage_measurement_preserves_read_only_health_contract(self):
        policy, digest = self.storage_policy()
        result = self.inspect(storage_policy_path=policy, storage_policy_sha256=digest)
        self.assertEqual(result["status"], "reported_current")
        self.assertEqual(result["storage_policy_status"], "sufficient")
        self.assertEqual(result["storage_policy_sha256"], digest)
        self.assertTrue(result["storage_headroom"]["headroom_sufficient"])
        self.assertFalse(result["storage_headroom"]["space_reserved"])
        self.assertFalse(result["storage_headroom"]["full_pilot_capacity_proven"])
        self.assertFalse(result["operator_attention_required"])
        self.assertFalse(result["safe_to_submit"])
        self.assertFalse(self.session.lock_path.exists())

    def test_insufficient_storage_refuses_operational_success(self):
        policy, digest = self.storage_policy()
        inspect_storage = health.storage_guard.inspect

        def constrained(value, paths):
            return inspect_storage(
                value,
                paths,
                probe=lambda _: {"device": 1, "available_bytes": 0, "available_inodes": 0},
            )

        with patch.object(health.storage_guard, "inspect", side_effect=constrained):
            result = self.inspect(storage_policy_path=policy, storage_policy_sha256=digest)
        self.assertEqual(result["status"], "storage_headroom_insufficient")
        self.assertEqual(result["paper_status"], "reported_current")
        self.assertEqual(result["storage_policy_status"], "insufficient")
        self.assertTrue(result["current_observation_verified"])
        self.assertTrue(result["operator_attention_required"])
        self.assertFalse(result["safe_to_submit"])

    def test_incomplete_or_changed_storage_policy_refuses(self):
        policy, digest = self.storage_policy()
        for options in (
            {"storage_policy_path": policy},
            {"storage_policy_sha256": digest},
            {"storage_policy_path": policy, "storage_policy_sha256": "0" * 64},
        ):
            with self.subTest(options=options):
                result = self.inspect(**options)
                self.assertFalse(result["current_observation_verified"])
                self.assertTrue(result["operator_attention_required"])
        original = policy.read_bytes()
        replacement = policy.with_suffix(".replacement")
        replacement.write_bytes(original)
        calls = 0

        def replace_on_final_observation(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                os.replace(replacement, policy)
            return self.collect(*args, **kwargs)

        with patch.object(health.ops, "collect", side_effect=replace_on_final_observation):
            result = health.inspect(
                self.session,
                self.evidence,
                self.backups,
                self.checkpoints,
                storage_policy_path=policy,
                storage_policy_sha256=digest,
                clock=self.clock,
            )
        self.assertEqual(result["phase"], "storage_recheck")
        self.assertEqual(result["storage_policy_status"], "unverified")
        self.assertFalse(result["current_observation_verified"])
        self.assertTrue(result["operator_attention_required"])

    def test_wrong_external_head_and_old_sample_are_refused(self):
        wrong = self.inspect(expected_head="0" * 64)
        self.assertEqual(wrong["phase"], "pilot_evidence")
        self.assertFalse(wrong["current_observation_verified"])
        self.data["strategies"][0]["checkpoint_sha256"] = "d" * 64
        changed = self.inspect()
        self.assertEqual(changed["phase"], "pilot_evidence")
        self.assertFalse(changed["current_observation_verified"])

    def test_missing_and_changed_backup_refuse_current_health(self):
        original = self.bundle.read_bytes()
        self.bundle.write_bytes(b"changed")
        result = self.inspect()
        self.assertEqual(result["phase"], "daily_backup")
        self.assertFalse(result["current_observation_verified"])
        self.bundle.write_bytes(original)
        self.receipt.unlink()
        result = self.inspect()
        self.assertEqual(result["phase"], "daily_backup")
        self.assertFalse(result["current_observation_verified"])

    def test_same_byte_backup_member_replacement_during_read_is_refused(self):
        for path, reader in (
            (self.bundle, health.stable_bundle_digest),
            (self.receipt, health.read_receipt),
        ):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(original)
                real_fstat = os.fstat
                replaced = False

                def replace_after_open(fd):
                    nonlocal replaced
                    info = real_fstat(fd)
                    if not replaced:
                        replaced = True
                        os.replace(replacement, path)
                    return info

                with patch.object(health.os, "fstat", side_effect=replace_after_open):
                    with self.assertRaises(supervisor.SupervisorError):
                        reader(path)
                self.assertTrue(replaced)
                self.assertEqual(path.read_bytes(), original)
        self.assertTrue(self.inspect()["current_observation_verified"])

    def test_linked_backup_members_are_not_accepted(self):
        for path in (self.bundle, self.receipt):
            with self.subTest(path=path.name):
                alias = path.with_suffix(".alias")
                os.link(path, alias)
                try:
                    result = self.inspect()
                    self.assertEqual(result["phase"], "daily_backup")
                    self.assertFalse(result["current_observation_verified"])
                finally:
                    alias.unlink()

    def test_backup_pair_replacement_after_digest_check_refuses_current_health(self):
        for path in (self.bundle, self.receipt):
            with self.subTest(path=path.name):
                replacement = path.with_suffix(".replacement")
                replacement.write_bytes(path.read_bytes())
                calls = 0

                def replace_on_final_observation(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        os.replace(replacement, path)
                    return self.collect(*args, **kwargs)

                with patch.object(health.ops, "collect", side_effect=replace_on_final_observation):
                    result = health.inspect(
                        self.session,
                        self.evidence,
                        self.backups,
                        self.checkpoints,
                        clock=self.clock,
                    )
                self.assertEqual(calls, 2)
                self.assertEqual(result["phase"], "backup_recheck")
                self.assertFalse(result["current_observation_verified"])
                self.assertTrue(result["operator_attention_required"])
                self.assertFalse(result["safe_to_submit"])

    def test_risk_blocked_is_not_reported_as_operational_success(self):
        self.now += 1000
        self.data["status"] = "risk_blocked"
        self.sample()
        result = self.inspect()
        self.assertEqual(result["status"], "risk_blocked")
        self.assertTrue(result["current_observation_verified"])
        self.assertTrue(result["operator_attention_required"])
        self.assertFalse(result["evidence"]["external_head_matched"])
        self.assertFalse(result["live_orders_enabled"])

    def test_new_stop_or_stale_observation_refuses_success(self):
        self.now += health.MAX_AGE_MS + 1
        result = self.inspect()
        self.assertFalse(result["current_observation_verified"])
        self.now -= health.MAX_AGE_MS + 1
        self.session.stop_path.touch()
        result = self.inspect()
        self.assertEqual(result["status"], "halted")
        self.assertFalse(result["current_observation_verified"])

    def test_receipt_mutation_during_backup_is_detected(self):
        original = health.backup_observation

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            path = pilot.anchor_path(self.anchors, 0)
            path.write_bytes(b"{}")
            return result

        with patch.object(health, "backup_observation", side_effect=change):
            result = self.inspect()
        self.assertEqual(result["phase"], "receipt_recheck")
        self.assertFalse(result["current_observation_verified"])

    def test_changed_paper_report_between_reads_is_not_current(self):
        changed = copy.deepcopy(self.data)
        changed["strategies"][0]["events"] += 1
        with patch.object(health.ops, "collect", side_effect=[self.data, changed]):
            result = health.inspect(
                self.session,
                self.evidence,
                self.backups,
                self.checkpoints,
                clock=self.clock,
            )
        self.assertEqual(result["phase"], "final_observation")
        self.assertFalse(result["current_observation_verified"])


if __name__ == "__main__":
    unittest.main()
