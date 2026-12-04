"""Network-free storage headroom and policy identity regression tests."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_storage_guard as guard
from tools import binance_public_archive as archive


def policy():
    return {
        "version": 1,
        "mode": "paper_storage_budget",
        "roles": {role: {"free_mib": 2, "free_inodes": 3} for role in guard.ROLES},
    }


class StorageGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = {role: self.root / role for role in guard.ROLES}

    def test_shared_filesystem_requires_sum_not_seven_independent_passes(self):
        def probe(_path):
            return {"device": 1, "available_bytes": 13 * guard.MIB, "available_inodes": 21}

        report = guard.inspect(policy(), self.paths, probe=probe)
        self.assertFalse(report["headroom_sufficient"])
        self.assertEqual(len(report["filesystem_groups"]), 1)
        row = report["filesystem_groups"][0]
        self.assertEqual(row["required_bytes"], 14 * guard.MIB)
        self.assertEqual(row["required_inodes"], 21)
        self.assertTrue(row["inodes_sufficient"])
        self.assertFalse(row["bytes_sufficient"])
        self.assertFalse(report["space_reserved"])
        self.assertFalse(report["safe_to_submit"])

    def test_separate_filesystems_and_conservative_minimum_measurement(self):
        def probe(path):
            backup = path.name == "backups"
            return {
                "device": 2 if backup else 1,
                "available_bytes": (12 if backup or path.name == "scratch" else 20) * guard.MIB,
                "available_inodes": 20,
            }

        report = guard.inspect(policy(), self.paths, probe=probe)
        self.assertTrue(report["headroom_sufficient"])
        self.assertFalse(report["failure_domains_verified"])
        self.assertEqual(len(report["filesystem_groups"]), 2)
        self.assertEqual(report["filesystem_groups"][0]["available_bytes"], 12 * guard.MIB)
        self.assertEqual(report["filesystem_groups"][1]["roles"], ["backups"])

    def test_inode_exhaustion_and_invalid_measurement_fail_closed(self):
        def probe(_path):
            return {"device": 1, "available_bytes": 100 * guard.MIB, "available_inodes": 20}

        result = guard.inspect(policy(), self.paths, probe=probe)
        self.assertFalse(result["headroom_sufficient"])
        self.assertFalse(result["filesystem_groups"][0]["inodes_sufficient"])
        with self.assertRaisesRegex(supervisor.SupervisorError, "storage_capacity_unavailable"):
            guard.inspect(
                policy(),
                self.paths,
                probe=lambda _: {"device": 1, "available_bytes": -1, "available_inodes": 100},
            )

    def test_policy_requires_all_roles_positive_integer_budgets_and_known_fields(self):
        for value in (0, -1, True, 1.5, guard.MAX_FREE_MIB + 1):
            changed = policy()
            changed["roles"]["backups"]["free_mib"] = value
            with self.subTest(value=value):
                with self.assertRaises(supervisor.SupervisorError):
                    guard.validate_policy(changed)
        changed = policy()
        del changed["roles"]["scratch"]
        with self.assertRaises(supervisor.SupervisorError):
            guard.validate_policy(changed)
        changed = policy()
        changed["roles"]["scratch"]["unknown"] = 1
        with self.assertRaises(supervisor.SupervisorError):
            guard.validate_policy(changed)

    def test_exact_policy_bytes_are_pinned_and_links_refused(self):
        path = self.root / "policy.json"
        raw = archive.canonical(policy()).encode("ascii")
        path.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(guard.load_policy(path, digest), policy())
        path.write_bytes(raw + b" ")
        with self.assertRaisesRegex(supervisor.SupervisorError, "storage_policy_digest_mismatch"):
            guard.load_policy(path, digest)
        link = self.root / "link.json"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            guard.load_policy(link, digest)
        link.unlink()
        os.link(path, link)
        with self.assertRaisesRegex(supervisor.SupervisorError, "unsafe_storage_policy_file"):
            guard.load_policy(path, digest)

    def test_policy_replacement_with_identical_bytes_is_refused(self):
        path = self.root / "policy.json"
        raw = archive.canonical(policy()).encode("ascii")
        path.write_bytes(raw)
        replacement = self.root / "replacement.json"
        replacement.write_bytes(raw)
        real_fstat = os.fstat
        replaced = False

        def replace_after_open(fd):
            nonlocal replaced
            info = real_fstat(fd)
            if not replaced:
                replaced = True
                os.replace(replacement, path)
            return info

        with patch.object(guard.os, "fstat", side_effect=replace_after_open):
            with self.assertRaisesRegex(supervisor.SupervisorError, "storage_policy_changed"):
                guard.load_policy(path, hashlib.sha256(raw).hexdigest())
        self.assertTrue(replaced)
        self.assertEqual(path.read_bytes(), raw)

    def test_directory_replacement_on_same_device_is_refused(self):
        path = self.root / "probe"
        path.mkdir()
        moved = self.root / "original"
        device = path.stat().st_dev
        real_statvfs = os.statvfs

        def replace_during_probe(fd):
            self.assertIsInstance(fd, int)
            usage = real_statvfs(fd)
            path.rename(moved)
            path.mkdir()
            self.assertEqual(path.stat().st_dev, device)
            return usage

        with patch.object(guard.os, "statvfs", side_effect=replace_during_probe):
            with self.assertRaisesRegex(supervisor.SupervisorError, "storage_directory_changed"):
                guard.filesystem(path)
        self.assertTrue(moved.is_dir())
        self.assertTrue(path.is_dir())

    def test_actual_host_filesystem_probe_without_writing(self):
        before = list(self.root.iterdir())
        measured = guard.filesystem(self.root)
        self.assertEqual(measured["device"], self.root.stat().st_dev)
        self.assertGreaterEqual(measured["available_bytes"], 0)
        self.assertGreaterEqual(measured["available_inodes"], 0)
        self.assertEqual(list(self.root.iterdir()), before)

    def test_statvfs_uses_available_blocks_and_refuses_readonly_or_unknown_inodes(self):
        usage = SimpleNamespace(f_flag=0, f_frsize=4096, f_bavail=100, f_favail=50, f_files=200)
        with patch.object(guard.os, "statvfs", return_value=usage):
            result = guard.filesystem(self.root)
            self.assertEqual(result["available_bytes"], 409_600)
            self.assertEqual(result["available_inodes"], 50)
            usage.f_flag = os.ST_RDONLY
            with self.assertRaisesRegex(supervisor.SupervisorError, "storage_location_readonly"):
                guard.filesystem(self.root)
            usage.f_flag = 0
            usage.f_files = 0
            with self.assertRaisesRegex(
                supervisor.SupervisorError, "storage_inode_capacity_unavailable"
            ):
                guard.filesystem(self.root)


if __name__ == "__main__":
    unittest.main()
