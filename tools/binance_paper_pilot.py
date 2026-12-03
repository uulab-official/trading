"""Explicit foreground orchestration of a local, credential-free PAPER pilot.

Collect public closed bars, advance existing simulated accounts, back up and
record sampled health evidence. No broker, daemon installation or live orders.
"""

import argparse
import os
import re
import sqlite3
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_paper_storage_guard as storage_guard
from tools import binance_public_archive as archive

ANCHOR_NAME = re.compile(r"sample-([0-9]{6})\.json\Z")


def require(condition, reason):
    supervisor.require(condition, reason)


def anchor_directory(session, checkpoint_dir):
    cfg = soak.configuration(session)
    identity = archive.digest("paper-pilot-operator-v1", cfg)
    return Path(checkpoint_dir) / f"pilot-{identity}"


def validate_paths(session, evidence, backup_dir, checkpoint_dir):
    backup_dir, checkpoint_dir = recovery.backup_directories(session, backup_dir, checkpoint_dir)
    evidence = soak.evidence_path(session, evidence)
    require(
        not evidence.is_relative_to(backup_dir) and not evidence.is_relative_to(checkpoint_dir),
        "evidence_must_be_separate_from_backups",
    )
    return evidence, backup_dir, anchor_directory(session, checkpoint_dir), checkpoint_dir


def initial_capacity(session, *, clock=archive.now_ms):
    """Conservative 14-day capacity check before making a public request."""
    status = archive.status(session.archive_path, clock=clock)
    cfg = status["identity"]
    archive.scenario_from_template(cfg, [], session.template)
    step = archive.INTERVALS[cfg["interval"]]
    target = (clock() - archive.CLOSE_GRACE_MS) // step * step - step
    require(
        cfg["start_ms"] <= session.start_ms <= target and session.start_ms % step == 0,
        "pilot_start_outside_completed_history",
    )
    count = (target - session.start_ms) // step + 1
    warmup = soak.integer(session.template["warmup_bars"])
    require(count >= max(2, warmup + 1), "insufficient_initial_closed_bars")
    extra = (soak.DURATION_MS + step - 1) // step + 1
    archive_count = (target - cfg["start_ms"]) // step + 1
    require(
        count + extra <= supervisor.bar_capacity(session)
        and 1 + (count + extra) * soak.MAX_EVENTS_PER_BAR <= supervisor.event_capacity(session)
        and archive_count + extra <= archive.MAX_ROWS,
        "insufficient_pilot_capacity",
    )
    require(
        status["status"] != "halted" and not archive.stop_requested(session.archive_path),
        "archive_stopped",
    )
    return {"initial_bars": count, "additional_bars_budget": extra}


def anchor_record(session, evidence_report):
    return {
        "version": 1,
        "mode": "paper_pilot_checkpoint",
        "live_orders_enabled": False,
        "configuration_sha256": archive.digest(
            "paper-pilot-operator-v1", soak.configuration(session)
        ),
        "samples": evidence_report["samples"],
        "head_sha256": evidence_report["head_sha256"],
    }


def anchor_path(directory, samples):
    return directory / f"sample-{samples:06d}.json"


def latest_anchor(session, evidence, directory, *, clock=archive.now_ms):
    """Require a complete immutable receipt sequence and exact local current head.

    A crash between evidence commit and receipt publication is intentionally
    refused on restart. Never reconstruct or replace the independent receipt.
    """
    require(directory.is_dir() and not directory.is_symlink(), "missing_pilot_anchor_directory")
    entries = []
    for entry in directory.iterdir():
        match = ANCHOR_NAME.fullmatch(entry.name)
        require(
            match is not None and len(entries) <= soak.MAX_SAMPLES, "invalid_pilot_anchor_member"
        )
        entries.append(int(match.group(1)))
    require(entries and sorted(entries) == list(range(len(entries))), "pilot_anchor_sequence_gap")
    last = len(entries) - 1
    expected = anchor_record(session, {"samples": 0, "head_sha256": ""})
    heads = []
    for seq in range(last + 1):
        path = supervisor.regular(anchor_path(directory, seq))
        require(path.stat().st_size <= 4096, "oversized_pilot_receipt")
        anchor = supervisor.load_json(path)
        require(isinstance(anchor, dict), "invalid_pilot_receipt")
        head = soak.digest_text(anchor.get("head_sha256"))
        require(
            type(anchor.get("version")) is int
            and type(anchor.get("samples")) is int
            and anchor.get("live_orders_enabled") is False
            and anchor == {**expected, "samples": seq, "head_sha256": head},
            "pilot_anchor_mismatch",
        )
        heads.append(head)
    report = soak.report(
        session, evidence, expected_head=heads[-1], expected_heads=heads, clock=clock
    )
    require(report["samples"] == last, "pilot_anchor_mismatch")
    return report


def new_evidence(session, evidence, directory, *, clock=archive.now_ms):
    require(
        not os.path.lexists(evidence) and not os.path.lexists(directory),
        "pilot_evidence_or_anchor_exists",
    )
    soak.create(session, evidence, clock=clock)
    directory.mkdir(mode=0o700)
    recovery.fsync_directory(directory.parent)
    report = soak.report(session, evidence, clock=clock)
    recovery.publish_json_exclusive(anchor_path(directory, 0), anchor_record(session, report))
    return report


def sample_and_anchor(session, evidence, directory, prior, *, clock=archive.now_ms):
    checked = soak.report(session, evidence, expected_head=prior["head_sha256"], clock=clock)
    require(checked["samples"] == prior["samples"], "pilot_sample_count_changed")
    current = soak.sample(session, evidence, clock=clock, expected_head=prior["head_sha256"])
    require(current["samples"] == prior["samples"] + 1, "pilot_sample_sequence_mismatch")
    recovery.publish_json_exclusive(
        anchor_path(directory, current["samples"]), anchor_record(session, current)
    )
    return current


def outcome(session, capture_status, state, evidence=None):
    return {
        "mode": "local_paper_pilot_operator",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "actual_broker_authentication_verified": False,
        "continuous_uptime_proven": False,
        "storage": "partitioned" if supervisor.is_partitioned(session) else "sqlite",
        "archive_status": capture_status,
        "paper_status": state["status"],
        "paper_reason": state["reason"],
        "evidence": evidence,
        "sample_receipt_published": evidence is not None,
        "sampled_window_complete": bool(
            state["status"] == "paper_current" and evidence and evidence["sampled_window_complete"]
        ),
    }


def require_unfinished_evidence(report, *, clock=archive.now_ms):
    """Do not collect into a completed or future-dated pilot journal."""
    last = report["last_sample_ms"]
    require(last is None or last <= clock(), "pilot_evidence_clock_regressed")
    require(report["historical_sampled_window_complete"] is False, "pilot_window_already_complete")


def inspect_start(
    session, evidence, anchors, *, initialize, begin_evidence, clock, latch_integrity=False
):
    """Shared read-only start checks; the real run repeats these under both locks."""
    require(not (initialize and begin_evidence), "conflicting_pilot_start_flags")
    state = supervisor.read_state(session)
    require(state["status"] != "halted", "paper_session_halted")
    require(not os.path.lexists(session.stop_path), "operator_stop")
    require(not archive.stop_requested(session.archive_path), "archive_stopped")
    if initialize:
        require(
            state["last_report"] is None and not any(session.directory.iterdir()),
            "initialization_requires_empty_session",
        )
    else:
        require(state["last_report"] is not None, "explicit_initialization_required")
    exists = os.path.lexists(evidence)
    capacity = None
    prior = None
    try:
        require(exists == os.path.lexists(anchors), "incomplete_pilot_evidence_pair")
        capture = archive.status(session.archive_path, clock=clock)
        require(capture["status"] != "halted", "archive_stopped")
        archive.scenario_from_template(capture["identity"], [], session.template)
        if exists:
            archive.existing_archive(evidence)
            prior = latest_anchor(session, evidence, anchors, clock=clock)
            last = prior["last_sample_ms"]
            require(last is None or last <= clock(), "pilot_evidence_clock_regressed")
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        # Only the foreground operator, holding both owner locks, may latch.
        # A pure configuration preflight must never write state or create files.
        if latch_integrity and state["last_report"] is not None:
            supervisor.publish(session, state, "halted", "pilot_startup_integrity_refused", clock)
        raise
    require(not (exists and (begin_evidence or initialize)), "pilot_evidence_already_exists")
    if exists:
        require_unfinished_evidence(prior, clock=clock)
    else:
        require(begin_evidence or initialize, "explicit_begin_evidence_required")
        archive.new_archive_path(evidence)
        capacity = initial_capacity(session, clock=clock)
    return state, prior, capacity, capture


def preflight(
    session,
    evidence,
    backup_dir,
    checkpoint_dir,
    *,
    initialize=False,
    begin_evidence=False,
    poll_seconds=300,
    storage_policy=None,
    clock=archive.now_ms,
):
    """Inspect a proposed local PAPER startup without collecting or starting a worker."""
    require(type(poll_seconds) is int and 60 <= poll_seconds <= 300, "invalid_pilot_poll_seconds")
    evidence, _backups, anchors, _checkpoints = validate_paths(
        session, evidence, backup_dir, checkpoint_dir
    )
    state, prior, capacity, capture = inspect_start(
        session,
        evidence,
        anchors,
        initialize=initialize,
        begin_evidence=begin_evidence,
        clock=clock,
    )
    start_mode = "initialize" if initialize else "resume"
    if begin_evidence:
        start_mode = "begin_evidence"
    storage = None
    if storage_policy is not None:
        storage = storage_guard.check(session, evidence, _backups, _checkpoints, storage_policy)
    return {
        "version": 1,
        "mode": "local_paper_pilot_preflight",
        "configuration_checks_pass": storage is None or storage["headroom_sufficient"],
        "storage_headroom": storage,
        "startup_authorized": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "actual_broker_authentication_verified": False,
        "owner_locks_verified": False,
        "market_request_performed": False,
        "storage": "partitioned" if supervisor.is_partitioned(session) else "sqlite",
        "configuration_sha256": archive.digest(
            "paper-pilot-operator-v1", soak.configuration(session)
        ),
        "symbol": capture["identity"]["symbol"],
        "interval": capture["identity"]["interval"],
        "archive_status": capture["status"],
        "capture_current": capture["capture_current"],
        "paper_status": state["status"],
        "start_mode": start_mode,
        "poll_seconds": poll_seconds,
        "capacity_plan": capacity,
        "retained_evidence": prior,
    }


def run_locked(
    session,
    evidence,
    backup_dir,
    anchors,
    checkpoint_dir,
    runner,
    *,
    initialize,
    begin_evidence,
    loop,
    poll_seconds,
    clock=archive.now_ms,
    fetch=archive.public_get,
    emit=None,
    sleep=time.sleep,
    storage_policy=None,
):
    """Both existing owner locks must be held for this entire foreground run."""
    state, prior, _capacity, _capture = inspect_start(
        session,
        evidence,
        anchors,
        initialize=initialize,
        begin_evidence=begin_evidence,
        clock=clock,
        latch_integrity=True,
    )

    def check_storage():
        if storage_policy is not None:
            report = storage_guard.check(
                session, evidence, backup_dir, checkpoint_dir, storage_policy
            )
            require(report["headroom_sufficient"], "insufficient_paper_storage_headroom")

    last_backup_day = None
    while True:
        began = time.monotonic()
        # Stop before a public request, even if a STOP appeared during sleep.
        if os.path.lexists(session.stop_path) or archive.stop_requested(session.archive_path):
            state = supervisor.publish(session, state, "halted", "operator_stop", clock)
            result = outcome(session, "not_collected", state, prior)
            if emit is not None:
                emit(result)
            return result
        # A free-space refusal happens before any public request or ledger cycle.
        try:
            check_storage()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            state = supervisor.read_state(session)
            if state["status"] != "halted":
                supervisor.publish(session, state, "halted", "pilot_storage_refused", clock)
            raise
        # A failed pre-cycle verification must not leave a healthy heartbeat.
        try:
            require(
                anchors == anchor_directory(session, checkpoint_dir), "pilot_configuration_changed"
            )
            if prior is not None:
                # Revalidate every separately retained receipt, not just the
                # latest one. Older missing or altered receipts must halt an
                # already-running pilot before its next public request.
                checked = latest_anchor(session, evidence, anchors, clock=clock)
                require(
                    checked["samples"] == prior["samples"]
                    and checked["head_sha256"] == prior["head_sha256"]
                    and checked["independent_head_verified"] is True,
                    "pilot_anchor_mismatch",
                )
                require_unfinished_evidence(checked, clock=clock)
        except (
            OSError,
            ValueError,
            sqlite3.Error,
            KeyError,
            TypeError,
            RuntimeError,
            IndexError,
            AttributeError,
        ):
            state = supervisor.read_state(session)
            if state["status"] != "halted":
                supervisor.publish(session, state, "halted", "pilot_precycle_refused", clock)
            raise
        # A STOP may arrive while the full retained history is being audited.
        # Do not make a public request in that case.
        if os.path.lexists(session.stop_path) or archive.stop_requested(session.archive_path):
            state = supervisor.publish(session, state, "halted", "operator_stop", clock)
            result = outcome(session, "not_collected", state, prior)
            if emit is not None:
                emit(result)
            return result
        try:
            capture_status = archive.sync_once(session.archive_path, fetch=fetch, clock=clock)
            if capture_status == "halted":
                state = supervisor.publish(session, state, "halted", "public_archive_halted", clock)
            elif capture_status == "caught_up" or not initialize:
                state = supervisor.cycle(session, initialize=initialize, runner=runner, clock=clock)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
            state = supervisor.read_state(session)
            supervisor.publish(session, state, "halted", "pilot_cycle_refused", clock)
            raise
        # A new account may only initialize on a complete current archive.
        if initialize and state["last_report"] is None:
            result = outcome(session, capture_status, state)
            if emit is not None:
                emit(result)
            return result
        initialize = False
        try:
            if state["status"] == "paper_current":
                check_storage()
                day = state["last_success_ms"] // 86_400_000
                if day != last_backup_day:
                    recovery.daily_backup_locked(session, backup_dir, checkpoint_dir)
                    last_backup_day = day
                if prior is None:
                    check_storage()
                    prior = new_evidence(session, evidence, anchors, clock=clock)
            if prior is not None:
                check_storage()
                prior = sample_and_anchor(session, evidence, anchors, prior, clock=clock)
                if prior["sampled_window_complete"] or prior["historical_sampled_window_complete"]:
                    # Qualifying evidence must be checked against every external
                    # receipt, not only the newest anchor and the database head.
                    checked = latest_anchor(session, evidence, anchors, clock=clock)
                    require(
                        checked["samples"] == prior["samples"]
                        and checked["head_sha256"] == prior["head_sha256"]
                        and checked["historical_sampled_window_complete"] is True
                        and checked["independent_head_verified"] is True,
                        "pilot_completion_receipts_unverified",
                    )
                    prior = checked
        except (
            OSError,
            ValueError,
            sqlite3.Error,
            KeyError,
            TypeError,
            RuntimeError,
            IndexError,
            AttributeError,
            zipfile.BadZipFile,
        ):
            # Keep both journals, the last successful report and all risk
            # latches. No automatic retry after ambiguous evidence publication.
            supervisor.publish(session, state, "halted", "pilot_evidence_or_backup_refused", clock)
            raise
        result = outcome(session, capture_status, state, prior)
        if emit is not None:
            emit(result)
        if (
            not loop
            or state["status"] == "halted"
            or prior is None
            or prior["historical_sampled_window_complete"]
        ):
            return result
        sleep(max(0, poll_seconds - (time.monotonic() - began)))


def run(
    session,
    evidence,
    backup_dir,
    checkpoint_dir,
    *,
    initialize=False,
    begin_evidence=False,
    loop=False,
    poll_seconds=300,
    clock=archive.now_ms,
    fetch=archive.public_get,
    emit=None,
    storage_policy=None,
):
    require(type(poll_seconds) is int and 60 <= poll_seconds <= 300, "invalid_pilot_poll_seconds")
    evidence, backups, anchors, checkpoints = validate_paths(
        session, evidence, backup_dir, checkpoint_dir
    )
    with (
        archive.owner(session.archive_path),
        supervisor.owner(session) as lock_fd,
        supervisor.IncrementalRunner(session, lock_fd) as runner,
    ):
        try:
            return run_locked(
                session,
                evidence,
                backups,
                anchors,
                checkpoints,
                runner,
                initialize=initialize,
                begin_evidence=begin_evidence,
                loop=loop,
                poll_seconds=poll_seconds,
                clock=clock,
                fetch=fetch,
                emit=emit,
                storage_policy=storage_policy,
            )
        except KeyboardInterrupt:
            state = supervisor.read_state(session)
            if state["status"] != "halted":
                supervisor.publish(session, state, "stopped", "operator_interrupt", clock)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--allow-public-collection", action="store_true")
    mode.add_argument("--preflight", action="store_true")
    recovery.add_session_arguments(parser)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--begin-evidence", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=300)
    parser.add_argument("--storage-policy", type=Path)
    parser.add_argument("--storage-policy-sha256")
    args = parser.parse_args(argv)
    try:
        require(
            (args.storage_policy is None) == (args.storage_policy_sha256 is None),
            "storage_policy_and_digest_required_together",
        )
        storage_policy = None
        if args.storage_policy is not None:
            storage_policy = storage_guard.load_policy(
                args.storage_policy, args.storage_policy_sha256
            )
        session = recovery.cli_session(args)
        if args.preflight:
            result = preflight(
                session,
                args.evidence,
                args.backup_dir,
                args.checkpoint_dir,
                initialize=args.initialize,
                begin_evidence=args.begin_evidence,
                poll_seconds=args.poll_seconds,
                storage_policy=storage_policy,
            )
            print(archive.canonical(result))
            return 0 if result["configuration_checks_pass"] else 2
        result = run(
            session,
            args.evidence,
            args.backup_dir,
            args.checkpoint_dir,
            initialize=args.initialize,
            begin_evidence=args.begin_evidence,
            loop=args.loop,
            poll_seconds=args.poll_seconds,
            emit=lambda data: print(archive.canonical(data), flush=True),
            storage_policy=storage_policy,
        )
        healthy = (
            result["paper_status"] == "paper_current"
            and result["evidence"] is not None
            and result["evidence"]["last_status"] in soak.GOOD
            and result["evidence"]["evidence_current"] is True
        )
        return 0 if healthy else 2
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Paper pilot refused; preserve evidence and review local state.\n")


if __name__ == "__main__":
    raise SystemExit(main())
