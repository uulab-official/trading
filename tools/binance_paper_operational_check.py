"""One-shot local PAPER operations check: archive, account, evidence, backup.

Read-only observations, no market requests, no broker keys, no repair or
worker start. Not a liveness proof or authorization for any order.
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
from tools import binance_paper_ops as ops
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_paper_storage_guard as storage_guard
from tools import binance_public_archive as archive

MAX_RECEIPT = 4096
MAX_AGE_MS = 180_000
BACKUP_FIELDS = {
    "version",
    "mode",
    "live_orders_enabled",
    "utc_day",
    "session_sha256",
    "bundle_name",
    "bundle_sha256",
    "report_sha256",
    "archive_head_sha256",
}


def require(condition, reason):
    supervisor.require(condition, reason)


def read_receipt(path):
    """Hash and parse the same bounded regular-file bytes."""
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= MAX_RECEIPT,
            "invalid_backup_receipt_file",
        )
        raw = handle.read(MAX_RECEIPT + 1)
        require(len(raw) == info.st_size, "invalid_backup_receipt_size")
        final = path.lstat()
        require(
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            == (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns)
            and final.st_nlink == 1,
            "backup_receipt_changed",
        )
    value = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(isinstance(value, dict), "invalid_backup_receipt")
    return value, hashlib.sha256(raw).hexdigest()


def backup_observation(session, backups, checkpoints, observation):
    """Match the successful report's UTC-day bundle to its local receipt.

    This is a byte-integrity check, not a second economic replay of the ZIP.
    """
    session_id = soak.digest_text(observation["session_sha256"])
    day = soak.integer(observation["supervisor"]["last_success_ms"], 1) // 86_400_000
    kind = "partitioned-" if supervisor.is_partitioned(session) else ""
    name = f"paper-{kind}{session_id}-{day}"
    path = checkpoints / f"{name}.json"
    bundle = backups / f"{name}.zip"
    require(path.is_file() and bundle.is_file(), "daily_backup_pair_missing")
    receipt, digest = read_receipt(path)
    require(
        set(receipt) == BACKUP_FIELDS
        and type(receipt["version"]) is int
        and receipt["version"] == 1
        and receipt["mode"] == "paper_daily_backup"
        and receipt["live_orders_enabled"] is False
        and type(receipt["utc_day"]) is int
        and receipt["utc_day"] == day
        and receipt["session_sha256"] == session_id
        and receipt["bundle_name"] == bundle.name,
        "daily_backup_receipt_mismatch",
    )
    for field in ("bundle_sha256", "report_sha256", "archive_head_sha256"):
        soak.digest_text(receipt[field])
    identity = recovery.sha_file(bundle, recovery.MAX_BUNDLE)
    require(
        identity["size"] > 0 and identity["sha256"] == receipt["bundle_sha256"],
        "daily_backup_digest_mismatch",
    )
    # The saved public-history head must still be present in the observed
    # session's archive. ops.collect audits that archive before and after.
    with archive.connection(session.archive_path, readonly=True) as db:
        row = db.execute(
            "SELECT open_ms FROM bars WHERE hash=? LIMIT 1",
            (receipt["archive_head_sha256"],),
        ).fetchone()
    require(
        row is not None and row[0] <= observation["archive"]["last_open_ms"],
        "daily_backup_archive_prefix_mismatch",
    )
    require(read_receipt(path)[1] == digest, "backup_receipt_changed")
    return {
        "utc_day": day,
        "bundle_sha256": receipt["bundle_sha256"],
        "receipt_sha256": digest,
        "bytes": identity["size"],
        "digest_matches_local_receipt": True,
        "economic_replay_performed": False,
    }


def observed_key(data):
    """Only stable observation identity, not request-local display timestamps."""
    return (
        data["status"],
        data["verification"],
        data["session_sha256"],
        data["report_archive_head"],
        data["input_bar_count"],
        data["archive"],
        data["supervisor"],
        data["strategies"],
    )


def evidence_observation(session, evidence, anchors, observation, *, expected_head, clock):
    report = pilot.latest_anchor(session, evidence, anchors, clock=clock)
    require(report["independent_head_verified"] is True, "local_receipt_chain_unverified")
    head = soak.digest_text(report["head_sha256"])
    if expected_head is not None:
        require(head == soak.digest_text(expected_head), "external_evidence_head_mismatch")
    cfg = soak.configuration(session)
    with archive.connection(evidence, readonly=True) as db:
        db.execute("BEGIN")
        coverage, actual = soak.audit(db, cfg)
        require(
            actual == head and coverage.count == report["samples"],
            "evidence_changed_during_review",
        )
        last = coverage.last
        require(last is not None, "no_pilot_observations")
        detail = last["evidence"]
        require(last["status"] in soak.GOOD and detail is not None, "last_sample_not_healthy")
        require(
            detail["session_sha256"] == observation["session_sha256"]
            and detail["archive_head"] == observation["report_archive_head"]
            and detail["bar_count"] == observation["input_bar_count"]
            and detail["last_open_ms"] == observation["archive"]["last_open_ms"]
            and detail["archive_success_ms"] == observation["archive"]["last_success_ms"]
            and detail["paper_success_ms"] == observation["supervisor"]["last_success_ms"]
            and detail["accounts"]
            == [
                {"id": row["id"], "sequence": row["events"], "hash": row["checkpoint_sha256"]}
                for row in observation["strategies"]
            ],
            "pilot_sample_not_bound_to_current_report",
        )
        require(last["status"] == observation["status"], "pilot_sample_status_changed")
        last_ms = last["finished_ms"]
        deep_ms = coverage.last_deep_ms
    return {
        "head_sha256": head,
        "samples": report["samples"],
        "last_sample_ms": last_ms,
        "last_deep_ms": deep_ms,
        "local_receipt_chain_verified": True,
        "external_head_matched": expected_head is not None,
        "historical_sampled_window_complete": report["historical_sampled_window_complete"],
    }


def inspect(
    session,
    evidence,
    backups,
    checkpoints,
    *,
    expected_head=None,
    storage_policy=None,
    clock=archive.now_ms,
):
    result = {
        "version": 1,
        "mode": "local_paper_operations_check",
        "status": "unverified",
        "phase": "paths",
        "as_of_ms": clock(),
        "current_observation_verified": False,
        "operator_attention_required": True,
        "market_request_performed": False,
        "atomic_observation": False,
        "continuous_uptime_proven": False,
        "profitability_proven": False,
        "actual_broker_authentication_verified": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "paper_status": None,
        "evidence": None,
        "backup": None,
        "storage_policy_supplied": storage_policy is not None,
        "storage_headroom": None,
        "storage_headroom_rechecked": False,
    }

    def check_storage(phase):
        result["phase"] = phase
        result["storage_headroom"] = None
        measured = storage_guard.check(session, evidence, backups, checkpoints, storage_policy)
        result["storage_headroom"] = measured
        if measured["headroom_sufficient"] is not True:
            result["status"] = "storage_headroom_insufficient"
            result["as_of_ms"] = clock()
            return False
        return True

    try:
        evidence, backups, anchors, checkpoints = pilot.validate_paths(
            session, evidence, backups, checkpoints
        )
        if storage_policy is not None and not check_storage("storage_headroom"):
            return result
        result["phase"] = "paper_observation"
        first = ops.collect(session, clock=clock, max_age_ms=MAX_AGE_MS)
        require(
            first["live_orders_enabled"] is False and first["safe_to_submit"] is False,
            "unsafe_observation",
        )
        result["paper_status"] = first["status"]
        if first["status"] not in soak.GOOD:
            result["status"] = first["status"]
            result["as_of_ms"] = clock()
            return result
        result["phase"] = "pilot_evidence"
        result["evidence"] = evidence_observation(
            session, evidence, anchors, first, expected_head=expected_head, clock=clock
        )
        result["phase"] = "daily_backup"
        result["backup"] = backup_observation(session, backups, checkpoints, first)

        result["phase"] = "receipt_recheck"
        checked = result["evidence"]
        latest = pilot.latest_anchor(session, evidence, anchors, clock=clock)
        require(
            latest["independent_head_verified"] is True
            and latest["head_sha256"] == checked["head_sha256"]
            and latest["samples"] == checked["samples"]
            and latest["historical_sampled_window_complete"]
            is checked["historical_sampled_window_complete"],
            "evidence_changed_during_review",
        )
        if storage_policy is not None:
            if not check_storage("storage_recheck"):
                return result
            result["storage_headroom_rechecked"] = True
        result["phase"] = "final_observation"
        final = ops.collect(session, clock=clock, max_age_ms=MAX_AGE_MS)
        finished = clock()
        result["as_of_ms"] = finished
        result["paper_status"] = final["status"]
        if final["status"] not in soak.GOOD:
            result["status"] = final["status"]
            return result
        require(
            final["live_orders_enabled"] is False and final["safe_to_submit"] is False,
            "unsafe_final_observation",
        )
        require(observed_key(first) == observed_key(final), "paper_observation_changed")
        # No second long full-chain audit after the final market-state read.
        # Check the observed evidence tail once more; a concurrent writer can
        # still move any of these files after the point-in-time check.
        with archive.connection(evidence, readonly=True) as db:
            rows = db.execute("SELECT count, head FROM soak_meta LIMIT 2").fetchall()
        require(
            len(rows) == 1
            and rows[0]["count"] == checked["samples"]
            and rows[0]["head"] == checked["head_sha256"],
            "evidence_changed_during_review",
        )
        finished = clock()
        require(
            latest["evidence_current"] is True
            and 0 <= finished - checked["last_sample_ms"] <= soak.MAX_GAP_MS
            and checked["last_deep_ms"] is not None
            and 0 <= finished - checked["last_deep_ms"] <= soak.MAX_DEEP_GAP_MS
            and 0 <= finished - final["archive"]["last_success_ms"] <= MAX_AGE_MS
            and 0 <= finished - final["supervisor"]["last_success_ms"] <= MAX_AGE_MS,
            "operations_observation_stale",
        )
        step = archive.INTERVALS[final["archive"]["interval"]]
        target = (finished - archive.CLOSE_GRACE_MS) // step * step - step
        require(target == final["archive"]["last_open_ms"], "new_closed_bar_not_observed")
        if os.path.lexists(session.stop_path) or archive.stop_requested(session.archive_path):
            result["status"] = "halted"
            result["as_of_ms"] = finished
            return result
        result["as_of_ms"] = finished
        result["phase"] = "complete"
        if checked["historical_sampled_window_complete"]:
            result["status"] = "pilot_window_complete"
            return result
        result["current_observation_verified"] = True
        result["status"] = final["status"]
        result["operator_attention_required"] = final["status"] != "reported_current"
        return result
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError, AttributeError):
        # Do not leak paths, raw replies or record contents in machine output.
        result["status"] = "integrity_or_freshness_unverified"
        result["as_of_ms"] = clock()
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    recovery.add_session_arguments(parser)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--expected-head")
    parser.add_argument("--storage-policy", type=Path)
    parser.add_argument("--storage-policy-sha256")
    args = parser.parse_args(argv)
    try:
        require(
            (args.storage_policy is None) == (args.storage_policy_sha256 is None),
            "storage_policy_and_digest_required_together",
        )
        policy = None
        if args.storage_policy is not None:
            policy = storage_guard.load_policy(args.storage_policy, args.storage_policy_sha256)
        result = inspect(
            recovery.cli_session(args),
            args.evidence,
            args.backup_dir,
            args.checkpoint_dir,
            expected_head=args.expected_head,
            storage_policy=policy,
        )
        print(archive.canonical(result))
        healthy = (
            result["current_observation_verified"] and not result["operator_attention_required"]
        )
        return 0 if healthy else 2
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        print("Paper operations check refused local configuration.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
