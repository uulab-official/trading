"""Partitioned operator metadata and bundle path safety tests (no network)."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_recovery as recovery
from tools import paper_partition_files as files


class PartitionFilesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "forward-ma.partition"
        self.directory.mkdir()
        self.segments = self.directory / "segments"
        self.segments.mkdir()
        self.checkpoint = {"ledger_id": "account", "head": {"sequence": 1025, "hash": "c" * 64}}
        self.descriptor = {
            "first_sequence": 1,
            "last_sequence": 1024,
            "previous_hash": "a" * 64,
            "last_hash": "b" * 64,
            "bytes": 3,
            "sha256": "d" * 64,
        }
        self.name = f"segment-{1:012d}-{'d' * 64}.json"
        (self.segments / self.name).write_bytes(b"abc")
        self.catalog = self.directory / "catalog.sqlite"
        with sqlite3.connect(self.catalog) as db:
            db.execute("CREATE TABLE partition_meta (id, version, ledger_id, head_seq, head_hash)")
            db.execute(
                "INSERT INTO partition_meta VALUES (1, 1, 'account', 1025, ?)", ("c" * 64,)
            )
            db.execute("CREATE TABLE partition_segments (first_seq, descriptor)")
            db.execute(
                "INSERT INTO partition_segments VALUES (1, ?)", (json.dumps(self.descriptor),)
            )
            db.execute("CREATE TABLE partition_tail (seq, prev_hash, event_hash)")
            db.execute("INSERT INTO partition_tail VALUES (1025, ?, ?)", ("b" * 64, "c" * 64))

    def test_metadata_check_distinguishes_current_tail_and_missing_segment(self):
        self.assertEqual(
            files.check_head(self.directory, self.checkpoint),
            {self.name: {"size": 3, "sha256": "d" * 64}},
        )
        (self.segments / self.name).unlink()
        with self.assertRaises(OSError):
            files.check_head(self.directory, self.checkpoint)

    def test_wrong_descriptor_or_tail_is_refused(self):
        with sqlite3.connect(self.catalog) as db:
            db.execute("UPDATE partition_tail SET prev_hash=?", ("0" * 64,))
        with self.assertRaises(supervisor.SupervisorError):
            files.check_head(self.directory, self.checkpoint)
        with sqlite3.connect(self.catalog) as db:
            db.execute("UPDATE partition_tail SET prev_hash=?", ("b" * 64,))
            self.descriptor["first_sequence"] = 2
            db.execute("UPDATE partition_segments SET descriptor=?", (json.dumps(self.descriptor),))
        with self.assertRaises(supervisor.SupervisorError):
            files.check_head(self.directory, self.checkpoint)

    def test_partitioned_report_capacity_requires_explicit_backend(self):
        report = {
            "max_event_count": supervisor.MAX_PARTITION_EVENTS,
            "max_bar_count": 65_536,
        }
        self.assertEqual(
            supervisor.validate_storage_report(report, True), supervisor.MAX_PARTITION_EVENTS
        )
        with self.assertRaises(supervisor.SupervisorError):
            supervisor.validate_storage_report(report, False)
        with self.assertRaises(supervisor.SupervisorError):
            supervisor.validate_storage_report({"max_event_count": 196608}, True)

    def test_partition_bundle_manifest_allows_only_fixed_member_paths(self):
        base = {
            "version": 2,
            "storage": "partitioned",
            "mode": "paper_recovery_bundle",
            "live_orders_enabled": False,
            "start_ms": 1,
            "max_failures": 3,
            "archive_head_sha256": "a" * 64,
            "report_archive_head_sha256": "b" * 64,
            "session_sha256": "c" * 64,
            "original_status": "halted",
            "original_failures": 0,
            "last_success_ms": 1,
        }
        names = [
            "archive.sqlite",
            "template.json",
            "report.json",
            "accounts/forward-ma.partition/catalog.sqlite",
            f"accounts/forward-ma.partition/segments/{self.name}",
        ]
        base["files"] = {name: {"size": 3, "sha256": "e" * 64} for name in names}
        self.assertEqual(recovery.validate_manifest(base), base["files"])
        base["files"]["accounts/forward-ma.partition/segments/../../outside"] = {
            "size": 3,
            "sha256": "e" * 64,
        }
        with self.assertRaises(supervisor.SupervisorError):
            recovery.validate_manifest(base)


if __name__ == "__main__":
    unittest.main()
