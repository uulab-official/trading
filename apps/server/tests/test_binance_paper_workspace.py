"""Offline tests for exclusive local paper workspace preparation."""

import hashlib
import json
import os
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
from tools import binance_paper_workspace_verify as verifier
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

    def verify(self, digest):
        return verifier.verify(self.target, digest, clock=lambda: self.now)

    def test_prepared_workspace_verification_preserves_every_file(self):
        prepared = self.prepare()
        manifest = self.target / workspace.MANIFEST
        digest = self.sha(manifest)
        before = verifier.pristine_members(self.target)
        self.now += STEP
        with (
            patch.object(archive, "public_get") as fetch,
            patch.object(pilot, "run") as run,
            patch.object(supervisor, "invoke_paper_binary") as invoke,
        ):
            result = self.verify(digest)
        self.assertEqual(verifier.pristine_members(self.target), before)
        self.assertEqual(self.sha(manifest), digest)
        self.assertEqual(result["configuration_sha256"], prepared["configuration_sha256"])
        self.assertEqual(result["capacity_plan"]["initial_bars"], 49)
        self.assertIs(result["prepared_inputs_match"], True)
        self.assertIs(result["archive_empty_verified"], True)
        self.assertIs(result["owner_locks_verified"], False)
        self.assertIs(result["atomic_snapshot"], False)
        for flag in verifier.FALSE_FLAGS:
            self.assertIs(result[flag], False)
        fetch.assert_not_called()
        run.assert_not_called()
        invoke.assert_not_called()

    def test_verification_rejects_changed_manifest_binary_or_template(self):
        self.prepare()
        manifest = self.target / workspace.MANIFEST
        digest = self.sha(manifest)
        original = manifest.read_bytes()
        manifest.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "workspace_manifest_digest_mismatch"):
            self.verify(digest)
        manifest.write_bytes(original)
        binary = self.binary.read_bytes()
        self.binary.write_bytes(binary + b"changed")
        with self.assertRaisesRegex(ValueError, "workspace_binary_digest_mismatch"):
            self.verify(digest)
        self.binary.write_bytes(binary)
        copied = self.target / "template.json"
        copied.write_bytes(copied.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "workspace_template_digest_mismatch"):
            self.verify(digest)

    def test_cargo_style_hardlinked_binary_requires_the_original_digest(self):
        alias = self.root / "cargo-binary-alias"
        os.link(self.binary, alias)
        self.assertEqual(self.binary.stat().st_nlink, 2)
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        self.assertTrue(self.verify(digest)["prepared_inputs_match"])
        alias.write_bytes(b"changed through the hardlink")
        with self.assertRaisesRegex(ValueError, "workspace_binary_digest_mismatch"):
            self.verify(digest)

    def test_mutable_workspace_files_still_require_single_link(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        for name in ("template.json", "archive.sqlite", workspace.MANIFEST):
            with self.subTest(name=name):
                alias = self.root / "unsafe-state-alias"
                os.link(self.target / name, alias)
                try:
                    with self.assertRaisesRegex(ValueError, "unsafe_prepared_workspace_file"):
                        self.verify(digest)
                finally:
                    alias.unlink()
        self.assertTrue(self.verify(digest)["prepared_inputs_match"])

    def test_verification_refuses_used_workspace_and_unsafe_paths(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        for path in (
            self.target / "accounts" / "account.sqlite",
            self.target / "archive.sqlite.owner",
            self.target / "pilot.sqlite",
        ):
            with self.subTest(path=path):
                path.touch()
                with self.assertRaises(ValueError):
                    self.verify(digest)
                self.assertTrue(path.exists())
                path.unlink()
        self.backups.chmod(0o755)
        with self.assertRaises(ValueError):
            self.verify(digest)
        self.backups.chmod(0o700)
        copied = self.target / "template.json"
        copied.unlink()
        copied.symlink_to(self.template)
        with self.assertRaises(ValueError):
            self.verify(digest)

    def test_verification_refuses_nonempty_wal_and_clock_regression(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        wal = self.target / "archive.sqlite-wal"
        wal.write_bytes(b"unexpected")
        wal.chmod(0o600)
        with self.assertRaises(ValueError):
            self.verify(digest)
        wal.write_bytes(b"")
        self.now -= 1
        with self.assertRaises(ValueError):
            self.verify(digest)

    def storage_policy(self):
        path = self.root / "storage-policy.json"
        value = {
            "version": 1,
            "mode": "paper_storage_budget",
            "roles": {
                role: {"free_mib": 1, "free_inodes": 1} for role in verifier.storage_guard.ROLES
            },
        }
        path.write_text(archive.canonical(value), encoding="ascii")
        return path, self.sha(path)

    def test_storage_review_reports_real_filesystem_groups_without_writes(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        policy, policy_sha = self.storage_policy()
        before = verifier.pristine_members(self.target)
        result = verifier.verify(
            self.target,
            digest,
            storage_policy_path=policy,
            storage_policy_sha256=policy_sha,
            clock=lambda: self.now,
        )
        self.assertEqual(result["storage_policy_sha256"], policy_sha)
        self.assertTrue(result["storage_headroom_verified"])
        self.assertTrue(result["storage_headroom"]["headroom_sufficient"])
        self.assertFalse(result["storage_headroom"]["space_reserved"])
        self.assertFalse(result["retention_failure_domains_verified"])
        self.assertFalse(result["startup_authorized"])
        self.assertFalse(result["safe_to_submit"])
        groups = result["storage_headroom"]["filesystem_groups"]
        self.assertEqual(sum(row["required_inodes"] for row in groups), 7)
        self.assertEqual(verifier.pristine_members(self.target), before)

    def test_storage_review_reports_insufficient_aggregate_capacity(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        policy, policy_sha = self.storage_policy()
        inspect = verifier.storage_guard.inspect

        def probe(_path):
            return {
                "device": 1,
                "available_bytes": 6 * verifier.storage_guard.MIB,
                "available_inodes": 7,
            }

        def constrained(policy, paths):
            return inspect(policy, paths, probe=probe)

        with patch.object(verifier.storage_guard, "inspect", side_effect=constrained):
            result = verifier.verify(
                self.target,
                digest,
                storage_policy_path=policy,
                storage_policy_sha256=policy_sha,
                clock=lambda: self.now,
            )
        self.assertFalse(result["storage_headroom_verified"])
        group = result["storage_headroom"]["filesystem_groups"][0]
        self.assertEqual(group["required_bytes"], 7 * verifier.storage_guard.MIB)
        self.assertFalse(group["bytes_sufficient"])
        self.assertTrue(group["inodes_sufficient"])
        self.assertFalse(result["startup_authorized"])

    def test_storage_review_requires_paired_exact_policy_and_safe_path(self):
        self.prepare()
        digest = self.sha(self.target / workspace.MANIFEST)
        policy, policy_sha = self.storage_policy()
        options = (
            ({"storage_policy_path": policy}, "workspace_storage_policy_pair_required"),
            (
                {"storage_policy_path": policy, "storage_policy_sha256": "0" * 64},
                "storage_policy_digest_mismatch",
            ),
        )
        for kwargs, reason in options:
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(ValueError, reason):
                    verifier.verify(self.target, digest, clock=lambda: self.now, **kwargs)
        alias = self.root / "policy-alias.json"
        alias.symlink_to(policy)
        with self.assertRaisesRegex(ValueError, "unsafe_workspace_storage_policy"):
            verifier.verify(
                self.target,
                digest,
                storage_policy_path=alias,
                storage_policy_sha256=policy_sha,
                clock=lambda: self.now,
            )

    def test_pinned_manifest_does_not_allow_arbitrary_arguments(self):
        record = self.prepare()
        manifest = self.target / workspace.MANIFEST
        record["preflight_argv"][0] = "--allow-public-collection"
        manifest.write_text(archive.canonical(record), encoding="ascii")
        with self.assertRaisesRegex(ValueError, "invalid_workspace_preflight_arguments"):
            self.verify(self.sha(manifest))


if __name__ == "__main__":
    unittest.main()
