"""Archive independently pinned PAPER pilot evidence and original receipts.

A portable historical review artifact, never an active-session restore or
an authorization to trade. Original path-bound configuration is preserved.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_public_archive as archive

MAX_DATABASE = 1024 * 1024 * 1024
MAX_RECEIPT = 4096
MODE = "historical_paper_pilot_evidence_archive"


def require(condition, reason):
    supervisor.require(condition, reason)


def check_config(cfg):
    fields = {
        "version",
        "session_identity_sha256",
        "binary_sha256",
        "interval",
        "start_ms",
        "strategies",
        "duration_ms",
        "max_gap_ms",
        "max_deep_gap_ms",
        "max_age_ms",
    }
    require(
        isinstance(cfg, dict)
        and set(cfg) in (fields, fields | {"storage"})
        and type(cfg["version"]) is int
        and cfg["version"] == 1,
        "invalid_archived_configuration",
    )
    require(cfg.get("storage") in (None, "partitioned"), "invalid_archived_storage")
    if "storage" in cfg:
        require(cfg["storage"] == "partitioned", "invalid_archived_storage")
    for name in ("session_identity_sha256", "binary_sha256"):
        soak.digest_text(cfg[name])
    require(cfg["interval"] in archive.INTERVALS, "invalid_archived_interval")
    step = archive.INTERVALS[cfg["interval"]]
    require(soak.integer(cfg["start_ms"], 1) % step == 0, "invalid_archived_start")
    ids = cfg["strategies"]
    require(
        isinstance(ids, list)
        and 1 <= len(ids) <= 8
        and all(isinstance(item, str) and recovery.IDENTIFIER.fullmatch(item) for item in ids)
        and len({item.lower() for item in ids}) == len(ids),
        "invalid_archived_strategies",
    )
    for key, expected in (
        ("duration_ms", soak.DURATION_MS),
        ("max_gap_ms", soak.MAX_GAP_MS),
        ("max_deep_gap_ms", soak.MAX_DEEP_GAP_MS),
        ("max_age_ms", soak.MAX_AGE_MS),
    ):
        require(type(cfg[key]) is int and cfg[key] == expected, "archived_policy_mismatch")
    return cfg


def file_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def read_small_json(path):
    """Parse and hash the same bounded bytes from a single private-file descriptor."""
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(before.st_mode)
            and before.st_nlink == 1
            and 0 < before.st_size <= MAX_RECEIPT,
            "unsafe_archived_json_file",
        )
        raw = handle.read(MAX_RECEIPT + 1)
        require(len(raw) == before.st_size, "archived_json_size_changed")
        require(
            file_identity(before)
            == file_identity(os.fstat(handle.fileno()))
            == file_identity(path.lstat()),
            "archived_json_changed_during_read",
        )
    value = json.loads(raw, object_pairs_hook=archive.unique_object)
    return value, {"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def receipts(directory, cfg, count):
    """Validate every original receipt and commit to its exact retained bytes."""
    directory = Path(directory)
    require(directory.is_dir() and not directory.is_symlink(), "invalid_receipt_directory")
    soak.integer(count, 0, soak.MAX_SAMPLES)
    names = set()
    for entry in directory.iterdir():
        require(len(names) <= count, "unexpected_receipt_member")
        match = pilot.ANCHOR_NAME.fullmatch(entry.name)
        require(match is not None, "unexpected_receipt_member")
        names.add(entry.name)
    require(len(names) == count + 1, "archive_receipt_count_mismatch")
    identity = archive.digest("paper-pilot-operator-v1", cfg)
    chain = archive.digest("paper-evidence-receipt-files-v1", identity)
    heads = []
    for seq in range(count + 1):
        path = pilot.anchor_path(directory, seq)
        require(path.name in names, "archive_receipt_sequence_gap")
        value, file_digest = read_small_json(path)
        require(isinstance(value, dict), "invalid_archived_receipt")
        head = soak.digest_text(value.get("head_sha256"))
        require(
            type(value.get("version")) is int
            and type(value.get("samples")) is int
            and value.get("live_orders_enabled") is False
            and value
            == {
                "version": 1,
                "mode": "paper_pilot_checkpoint",
                "live_orders_enabled": False,
                "configuration_sha256": identity,
                "samples": seq,
                "head_sha256": head,
            },
            "archived_receipt_mismatch",
        )
        chain = archive.digest("paper-evidence-receipt-file-v1", chain, seq, file_digest)
        heads.append(head)
    return heads, chain


def snapshot_database(source_path, target_path, cfg, heads):
    """Read a consistent committed SQLite snapshot, including its WAL content."""
    with archive.connection(source_path, readonly=True) as source:
        source.execute("BEGIN")
        page_count = source.execute("PRAGMA page_count").fetchone()[0]
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        require(0 < page_count * page_size <= MAX_DATABASE, "evidence_database_size")
        coverage, head = soak.audit(source, cfg, expected_heads=heads)
        require(coverage.count + 1 == len(heads) and head == heads[-1], "evidence_head_mismatch")
        archive.reserve_file(target_path)
        with archive.connection(target_path) as target:
            source.backup(target)
            require(
                target.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete",
                "evidence_backup_not_standalone",
            )
            require(
                [row[0] for row in target.execute("PRAGMA quick_check")] == ["ok"],
                "evidence_backup_sqlite_check_failed",
            )
    with target_path.open("rb") as handle:
        os.fsync(handle.fileno())


def audit_snapshot(database, directory, cfg, count, expected_head, *, clock):
    cfg = check_config(cfg)
    expected_head = soak.digest_text(expected_head)
    heads, receipt_chain = receipts(directory, cfg, count)
    require(heads[-1] == expected_head, "external_evidence_head_mismatch")
    with archive.connection(database, readonly=True) as db:
        db.execute("BEGIN")
        require(
            db.execute("PRAGMA journal_mode").fetchone()[0] == "delete",
            "evidence_backup_not_standalone",
        )
        require(
            [row[0] for row in db.execute("PRAGMA quick_check")] == ["ok"],
            "evidence_backup_sqlite_check_failed",
        )
        coverage, head = soak.audit(db, cfg, expected_heads=heads)
        require(coverage.count == count and head == expected_head, "evidence_head_mismatch")
        now = soak.integer(clock(), 1)
        require(
            coverage.last is None or coverage.last["finished_ms"] <= now,
            "future_archived_evidence",
        )
        result = coverage.report(now)
    return receipt_chain, result


def archive_directory(session, evidence, checkpoints, destination):
    destination = Path(destination)
    destination = destination.parent.resolve(strict=True) / destination.name
    require(not os.path.lexists(destination), "evidence_archive_destination_exists")
    protected = [
        session.directory,
        session.archive_path,
        session.binary,
        session.state_path,
        session.stop_path,
        session.lock_path,
        evidence,
        checkpoints,
    ]
    for source in (session.archive_path, evidence):
        protected.extend(
            Path(str(source) + suffix) for suffix in (".STOP", ".owner", "-wal", "-shm", "-journal")
        )
    for path in protected:
        path = Path(path).resolve()
        require(
            not destination.is_relative_to(path) and not path.is_relative_to(destination),
            "evidence_archive_path_overlap",
        )
    return destination


def capture(session, evidence, checkpoint_dir, destination, expected_head, *, clock=archive.now_ms):
    """Create a new review-only directory under both existing owner locks."""
    expected_head = soak.digest_text(expected_head)
    evidence = archive.existing_archive(soak.evidence_path(session, evidence))
    checkpoints = Path(checkpoint_dir)
    require(
        checkpoints.is_dir() and not checkpoints.is_symlink(),
        "invalid_checkpoint_directory",
    )
    anchors = pilot.anchor_directory(session, checkpoints.resolve(strict=True))
    destination = archive_directory(
        session, evidence, checkpoints.resolve(strict=True), destination
    )
    with archive.owner(session.archive_path), supervisor.owner(session):
        cfg = check_config(soak.configuration(session))
        prior = pilot.latest_anchor(session, evidence, anchors, clock=clock)
        require(prior["head_sha256"] == expected_head, "external_evidence_head_mismatch")
        count = soak.integer(prior["samples"], 1, soak.MAX_SAMPLES)
        heads, original_chain = receipts(anchors, cfg, count)
        require(heads[-1] == expected_head, "external_evidence_head_mismatch")
        destination.mkdir(mode=0o700)
        target_receipts = destination / "receipts"
        target_receipts.mkdir(mode=0o700)
        database = destination / "evidence.sqlite"
        snapshot_database(evidence, database, cfg, heads)
        for seq in range(count + 1):
            recovery.checked_copy(
                pilot.anchor_path(anchors, seq),
                pilot.anchor_path(target_receipts, seq),
                MAX_RECEIPT,
            )
        chain, report = audit_snapshot(
            database, target_receipts, cfg, count, expected_head, clock=clock
        )
        require(chain == original_chain, "archived_receipt_bytes_changed")
        require(soak.configuration(session) == cfg, "source_configuration_changed")
        final = pilot.latest_anchor(session, evidence, anchors, clock=clock)
        require(
            final["samples"] == count and final["head_sha256"] == expected_head,
            "source_evidence_changed",
        )
        require(
            receipts(anchors, cfg, count)[1] == original_chain,
            "source_receipt_bytes_changed",
        )
        manifest = {
            "version": 1,
            "mode": MODE,
            "configuration": cfg,
            "samples": count,
            "head_sha256": expected_head,
            "receipt_files_sha256": chain,
            "database": recovery.sha_file(database, MAX_DATABASE),
            "historical_sampled_window_complete": report["historical_sampled_window_complete"],
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "active_session_restore_supported": False,
        }
        # No manifest is published until the standalone DB and every receipt
        # have been verified. A partial directory is deliberately not reusable.
        recovery.fsync_tree_directories(destination)
        recovery.publish_json_exclusive(destination / "MANIFEST.json", manifest)
        recovery.fsync_directory(destination.parent)
        return recovery.sha_file(destination / "MANIFEST.json", MAX_RECEIPT)["sha256"]


def check_archive_members(directory):
    require(directory.is_dir() and not directory.is_symlink(), "invalid_evidence_archive")
    expected = {"MANIFEST.json", "evidence.sqlite", "receipts"}
    found = set()
    for path in directory.iterdir():
        require(path.name in expected, "incomplete_or_unexpected_archive_members")
        found.add(path.name)
    require(found == expected, "incomplete_or_unexpected_archive_members")


def verify(directory, expected_manifest, expected_head, *, clock=archive.now_ms):
    """Recheck a portable archive without the original host, keys or executable."""
    directory = Path(directory)
    check_archive_members(directory)
    manifest_path = directory / "MANIFEST.json"
    manifest, info = read_small_json(manifest_path)
    require(
        info["sha256"] == soak.digest_text(expected_manifest), "archive_manifest_digest_mismatch"
    )
    require(
        isinstance(manifest, dict)
        and set(manifest)
        == {
            "version",
            "mode",
            "configuration",
            "samples",
            "head_sha256",
            "receipt_files_sha256",
            "database",
            "historical_sampled_window_complete",
            "live_orders_enabled",
            "safe_to_submit",
            "active_session_restore_supported",
        }
        and type(manifest["version"]) is int
        and manifest["version"] == 1
        and manifest["mode"] == MODE,
        "invalid_evidence_archive_manifest",
    )
    for flag in ("live_orders_enabled", "safe_to_submit", "active_session_restore_supported"):
        require(manifest[flag] is False, "unsafe_evidence_archive_flag")
    require(
        manifest["head_sha256"] == soak.digest_text(expected_head),
        "external_evidence_head_mismatch",
    )
    count = soak.integer(manifest["samples"], 1, soak.MAX_SAMPLES)
    database = directory / "evidence.sqlite"
    require(
        isinstance(manifest["database"], dict) and set(manifest["database"]) == {"size", "sha256"},
        "invalid_archived_database_reference",
    )
    soak.integer(manifest["database"]["size"], 1, MAX_DATABASE)
    soak.digest_text(manifest["database"]["sha256"])
    soak.digest_text(manifest["receipt_files_sha256"])
    require(type(manifest["historical_sampled_window_complete"]) is bool, "invalid_completion_flag")
    require(
        recovery.sha_file(database, MAX_DATABASE) == manifest["database"],
        "archived_database_digest_mismatch",
    )
    chain, report = audit_snapshot(
        database,
        directory / "receipts",
        manifest["configuration"],
        count,
        expected_head,
        clock=clock,
    )
    require(chain == manifest["receipt_files_sha256"], "archived_receipt_digest_mismatch")
    require(
        report["historical_sampled_window_complete"]
        is manifest["historical_sampled_window_complete"],
        "archive_completion_mismatch",
    )
    # Catch changes during the independent SQLite replay, including new
    # SQLite sidecars. Readers still require trusted, immutable storage.
    _, final_chain = receipts(directory / "receipts", manifest["configuration"], count)
    require(final_chain == chain, "archive_changed_during_verification")
    require(
        recovery.sha_file(database, MAX_DATABASE) == manifest["database"]
        and read_small_json(manifest_path)[1] == info,
        "archive_changed_during_verification",
    )
    check_archive_members(directory)
    return {
        "version": 1,
        "mode": MODE,
        "manifest_sha256": expected_manifest,
        "head_sha256": expected_head,
        "samples": count,
        "historical_sampled_window_complete": report["historical_sampled_window_complete"],
        "first_qualifying_window": report["first_qualifying_window"],
        "receipt_sequence_verified": True,
        "current_health_verified": False,
        "continuous_uptime_proven": False,
        "profitability_proven": False,
        "active_session_restore_supported": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    save = sub.add_parser("capture")
    recovery.add_session_arguments(save)
    save.add_argument("--evidence", type=Path, required=True)
    save.add_argument("--checkpoint-dir", type=Path, required=True)
    save.add_argument("--destination", type=Path, required=True)
    save.add_argument("--expected-head", required=True)
    review = sub.add_parser("verify")
    review.add_argument("--directory", type=Path, required=True)
    review.add_argument("--expected-manifest-sha256", required=True)
    review.add_argument("--expected-head", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            manifest_sha = capture(
                recovery.cli_session(args),
                args.evidence,
                args.checkpoint_dir,
                args.destination,
                args.expected_head,
            )
            result = verify(args.destination, manifest_sha, args.expected_head)
        else:
            result = verify(args.directory, args.expected_manifest_sha256, args.expected_head)
        print(archive.canonical(result))
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        print("Paper evidence archive refused; preserve the original records.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
