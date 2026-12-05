"""Bounded real public-market PAPER smoke, never a persistent trading service."""

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_evidence_archive as retained
from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_operational_check as health
from tools import binance_paper_ops as ops
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_paper_storage_guard as storage_guard
from tools import binance_public_archive as archive
from tools import binance_public_research_trial as research

# Use the existing illustrative research settings, not a new recommendation.
WARMUP_SAMPLE_BARS = 48


def require(condition, reason):
    supervisor.require(condition, reason)


def sample_start(server_ms, interval):
    step = archive.INTERVALS[interval]
    latest = (server_ms - archive.CLOSE_GRACE_MS) // step * step - step
    start = latest - (WARMUP_SAMPLE_BARS - 1) * step
    require(start > 0, "invalid_public_sample_start")
    return start


def verify_observation(result, anchored, state, audit):
    """Reject a healthy-looking response without a valid first audited sample."""
    require(
        result["mode"] == "local_paper_pilot_operator"
        and result["live_orders_enabled"] is False
        and result["safe_to_submit"] is False
        and result["continuous_uptime_proven"] is False
        and result["sampled_window_complete"] is False
        and result["archive_status"] == "caught_up"
        and result["paper_status"] == "paper_current"
        and result["sample_receipt_published"] is True,
        "pilot_smoke_not_current",
    )
    evidence = result["evidence"]
    require(
        evidence["samples"] == 1
        and evidence["unhealthy_samples"] == 0
        and evidence["deep_audits"] == 1
        and evidence["last_status"] in soak.GOOD
        and evidence["sampled_window_complete"] is False
        and anchored["independent_head_verified"] is True
        and anchored["head_sha256"] == evidence["head_sha256"],
        "pilot_smoke_evidence_refused",
    )
    report = state["last_report"]
    require(
        state["status"] == "paper_current"
        and report["source"] == archive.SOURCE
        and report["live_orders_enabled"] is False
        and report["max_event_count"] == supervisor.MAX_PARTITION_EVENTS
        and WARMUP_SAMPLE_BARS <= report["input_bar_count"] <= WARMUP_SAMPLE_BARS + 1
        and audit["verification"] == soak.DEEP
        and audit["status"] in soak.GOOD
        and audit["report_archive_head"] == report["archive_head_sha256"],
        "pilot_smoke_audit_refused",
    )
    return report


def verify_operational_receipts(observed, archived, anchored, verified):
    """Bind the independently reviewed current state and historical archive."""
    head = soak.digest_text(anchored["head_sha256"])
    status = anchored["last_status"]
    require(
        status in soak.GOOD
        and observed["mode"] == "local_paper_operations_check"
        and observed["phase"] == "complete"
        and observed["status"] == status
        and observed["paper_status"] == status
        and observed["current_observation_verified"] is True
        and observed["operator_attention_required"] is (status != "reported_current"),
        "integrated_paper_health_refused",
    )
    for name in (
        "market_request_performed",
        "atomic_observation",
        "continuous_uptime_proven",
        "profitability_proven",
        "actual_broker_authentication_verified",
        "live_orders_enabled",
        "safe_to_submit",
    ):
        require(observed[name] is False, "unsafe_operational_receipt")
    evidence = observed["evidence"]
    backup = observed["backup"]
    require(
        evidence["head_sha256"] == head
        and evidence["samples"] == anchored["samples"] == 1
        and evidence["local_receipt_chain_verified"] is True
        and evidence["external_head_matched"] is True
        and evidence["historical_sampled_window_complete"] is False,
        "integrated_evidence_mismatch",
    )
    require(
        backup["bundle_sha256"] == soak.digest_text(verified["bundle_sha256"])
        and backup["digest_matches_local_receipt"] is True
        and backup["economic_replay_performed"] is False,
        "integrated_backup_mismatch",
    )
    require(
        archived["mode"] == retained.MODE
        and archived["head_sha256"] == head
        and archived["samples"] == 1
        and archived["receipt_sequence_verified"] is True
        and archived["historical_sampled_window_complete"] is False
        and archived["first_qualifying_window"] is None,
        "integrated_historical_archive_refused",
    )
    for name in (
        "current_health_verified",
        "continuous_uptime_proven",
        "profitability_proven",
        "active_session_restore_supported",
        "live_orders_enabled",
        "safe_to_submit",
    ):
        require(archived[name] is False, "unsafe_historical_archive")
    return {
        "operational_check_status": status,
        "operational_evidence_and_backup_verified": True,
        "historical_evidence_archive_verified": True,
        "historical_evidence_manifest_sha256": soak.digest_text(archived["manifest_sha256"]),
    }


def run(binary, output):
    """Collect a single real closed-bar sample; all account files are temporary."""
    started = time.monotonic()
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_paper_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "smoke_output_exists")
    cfg = research.TEMPLATE
    require(cfg["bars"] == [] and cfg["warmup_bars"] < WARMUP_SAMPLE_BARS, "invalid_smoke_template")
    with tempfile.TemporaryDirectory(prefix="actual-public-paper-smoke-") as temporary:
        root = Path(temporary)
        template = root / "template.json"
        recovery.write_json(template, cfg)
        # The server clock is checked against local UTC before choosing the
        # explicit fixed start. No synthetic time or fallback data.
        server = archive.read_clock(archive.public_get, archive.now_ms)
        start = sample_start(server, research.INTERVAL)
        path = root / "archive.sqlite"
        accounts = root / "accounts"
        backups = root / "backups"
        checkpoints = root / "checkpoints"
        for directory in (accounts, backups, checkpoints):
            directory.mkdir(mode=0o700)
        archive.create(path, research.SYMBOL, research.INTERVAL, start)
        session = supervisor.make_session(
            path, accounts, binary, template, start, 3, partitioned=True
        )
        evidence = root / "pilot.sqlite"
        # Small fixture-only floors to exercise the actual filesystem guard.
        # These are not a budget recommendation for a long-running session.
        policy = {
            "version": 1,
            "mode": "paper_storage_budget",
            "roles": {role: {"free_mib": 1, "free_inodes": 1} for role in storage_guard.ROLES},
        }
        preflight = pilot.preflight(
            session, evidence, backups, checkpoints, initialize=True, storage_policy=policy
        )
        require(
            preflight["configuration_checks_pass"] is True
            and preflight["storage_headroom"]["headroom_sufficient"] is True
            and preflight["storage_headroom"]["full_pilot_capacity_proven"] is False,
            "public_smoke_storage_refused",
        )
        result = pilot.run(
            session,
            evidence,
            backups,
            checkpoints,
            initialize=True,
            loop=False,
            storage_policy=policy,
        )
        anchored = pilot.latest_anchor(
            session, evidence, pilot.anchor_directory(session, checkpoints)
        )
        state = supervisor.read_state(session)
        audited = ops.collect(session, deep_audit=True)
        report = verify_observation(result, anchored, state, audited)
        receipts = list(checkpoints.glob("paper-partitioned-*.json"))
        require(len(receipts) == 1, "pilot_smoke_backup_receipt_missing")
        receipt = supervisor.load_json(supervisor.regular(receipts[0]))
        bundle_name = receipt["bundle_name"]
        require(
            bundle_name == Path(bundle_name).name and bundle_name.endswith(".zip"),
            "invalid_smoke_bundle_name",
        )
        verified = recovery.verify(backups / bundle_name, receipt["bundle_sha256"], binary)
        require(
            verified["session_sha256"] == report["session_sha256"]
            and verified["report_sha256"] == receipt["report_sha256"]
            and verified["archive_head_sha256"] == report["archive_head_sha256"],
            "pilot_smoke_backup_mismatch",
        )
        # The backup also restores to an independently audited STOP candidate.
        candidate = root / "restored"
        restored = recovery.restore(
            backups / bundle_name, receipt["bundle_sha256"], binary, candidate
        )
        recovered = recovery.session_at(candidate, binary, start, 3, partitioned=True)
        recovered_state = supervisor.read_state(recovered)
        require(
            restored["operator_review_required"] is True
            and recovered_state["status"] == "halted"
            and recovered_state["last_report"] == report
            and recovered.stop_path.is_file()
            and archive.stop_requested(recovered.archive_path),
            "pilot_smoke_restore_mismatch",
        )
        # Exercise the merged local health and portable evidence paths on
        # the actual public-data paper session, not opaque test backup bytes.
        retained_path = root / "historical-evidence"
        head = anchored["head_sha256"]
        manifest_sha = retained.capture(session, evidence, checkpoints, retained_path, head)
        archived = retained.verify(retained_path, manifest_sha, head)
        policy_path = root / "smoke-storage-policy.json"
        recovery.write_json(policy_path, policy)
        policy_sha = recovery.sha_file(policy_path, storage_guard.MAX_POLICY_BYTES)["sha256"]
        observed = health.inspect(
            session,
            evidence,
            backups,
            checkpoints,
            expected_head=head,
            storage_policy_path=policy_path,
            storage_policy_sha256=policy_sha,
        )
        require(
            observed["storage_policy_sha256"] == policy_sha
            and observed["storage_policy_status"] == "sufficient"
            and observed["storage_headroom"]["headroom_sufficient"] is True
            and observed["storage_headroom"]["space_reserved"] is False
            and observed["storage_headroom"]["full_pilot_capacity_proven"] is False,
            "operational_storage_check_refused",
        )
        integrated = verify_operational_receipts(observed, archived, anchored, verified)
        summary = {
            "version": 1,
            "mode": "actual_public_market_paper_smoke",
            **integrated,
            "storage_guard_exercised": True,
            "operational_storage_policy_verified": True,
            "full_pilot_storage_capacity_proven": False,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "operational_approval": False,
            "actual_broker_authentication_verified": False,
            "continuous_uptime_proven": False,
            "sampled_window_complete": False,
            "profitability_proven": False,
            "source": report["source"],
            "symbol": research.SYMBOL,
            "interval": research.INTERVAL,
            "start_open_ms": start,
            "bars": report["input_bar_count"],
            "archive_head_sha256": report["archive_head_sha256"],
            "session_sha256": report["session_sha256"],
            "strategy_count": len(report["accounts"]),
            "evidence_head_sha256": anchored["head_sha256"],
            "samples": anchored["samples"],
            "deep_audits": anchored["deep_audits"],
            "sample_status": anchored["last_status"],
            "bundle_sha256": verified["bundle_sha256"],
            "verified_stopped_restore": True,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
        recovery.write_json(output, summary)
        recovery.fsync_directory(output.parent)
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-collection", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(archive.canonical(run(args.binary, args.output)))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # Only local, fixed public reads; no raw responses or private data.
        parser.exit(2, "Actual public paper smoke refused; inspect the failed run.\n")


if __name__ == "__main__":
    raise SystemExit(main())
