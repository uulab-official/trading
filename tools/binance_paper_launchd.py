"""Export a manual-start macOS LaunchAgent for an existing local PAPER pilot.

No service installation, process launch, network request or broker execution.
"""

import argparse
import os
import plistlib
import sqlite3
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_storage_guard as storage_guard
from tools import binance_public_archive as archive


def require(condition, reason):
    supervisor.require(condition, reason)


def private_log_dir(path):
    path = Path(path)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
        "log_directory_must_be_private",
    )
    return path.resolve(strict=True)


def build_config(
    session,
    template_path,
    evidence,
    backup_dir,
    checkpoint_dir,
    log_dir,
    *,
    poll_seconds=300,
    storage_policy_path=None,
    storage_policy_sha256=None,
):
    require(
        (storage_policy_path is None) == (storage_policy_sha256 is None),
        "storage_policy_and_digest_required_together",
    )
    require(type(poll_seconds) is int and 60 <= poll_seconds <= 300, "invalid_poll")
    template_path = supervisor.regular(template_path)
    require(archive.read_template(template_path) == session.template, "template_changed")
    evidence, backups, anchors, checkpoints = pilot.validate_paths(
        session, evidence, backup_dir, checkpoint_dir
    )
    archive.existing_archive(evidence)
    state = supervisor.read_state(session)
    require(
        state["last_report"] is not None and state["status"] != "halted",
        "initialized_unhalted_session_required",
    )
    require(
        not os.path.lexists(session.stop_path) and not archive.stop_requested(session.archive_path),
        "operator_stop",
    )
    capture = archive.status(session.archive_path)
    require(capture["status"] != "halted", "archive_stopped")
    archive.scenario_from_template(capture["identity"], [], session.template)
    prior = pilot.latest_anchor(session, evidence, anchors)
    pilot.require_unfinished_evidence(prior)
    logs = private_log_dir(log_dir)
    for directory in (session.directory, backups, checkpoints):
        require(
            not logs.is_relative_to(directory) and not directory.is_relative_to(logs),
            "log_directory_overlaps_state",
        )
    for path in (session.archive_path, session.binary, template_path, evidence):
        require(not path.is_relative_to(logs), "log_directory_overlaps_input")
    label = "co.uulab.trading.paper-pilot." + anchors.name.removeprefix("pilot-")[:16]
    stdout = logs / f"{label}.stdout.log"
    stderr = logs / f"{label}.stderr.log"
    require(
        not os.path.lexists(stdout) and not os.path.lexists(stderr),
        "existing_log_path",
    )
    python = Path(sys.executable).absolute()
    require(python.is_file() and os.access(python, os.X_OK), "invalid_python")
    args = [
        str(python),
        "-B",
        str(ROOT / "tools/binance_paper_pilot.py"),
        "--allow-public-collection",
        "--archive",
        str(session.archive_path),
        "--template",
        str(template_path),
        "--binary",
        str(session.binary),
        "--session-dir",
        str(session.directory),
        "--start-open-ms",
        str(session.start_ms),
        "--max-failures",
        str(session.max_failures),
        "--evidence",
        str(evidence),
        "--backup-dir",
        str(backups),
        "--checkpoint-dir",
        str(checkpoints),
        "--loop",
        "--poll-seconds",
        str(poll_seconds),
    ]
    if supervisor.is_partitioned(session):
        args.append("--partitioned")
    if storage_policy_path is not None:
        policy_path = supervisor.regular(storage_policy_path)
        for directory in (session.directory, backups, checkpoints, logs):
            require(not policy_path.is_relative_to(directory), "storage_policy_overlaps_state")
        require(
            policy_path not in (session.archive_path, session.binary, template_path, evidence),
            "storage_policy_overlaps_input",
        )
        policy = storage_guard.load_policy(policy_path, storage_policy_sha256)
        report = storage_guard.check(session, evidence, backups, checkpoints, policy)
        require(report["headroom_sufficient"], "insufficient_paper_storage_headroom")
        args.extend(
            ["--storage-policy", str(policy_path), "--storage-policy-sha256", storage_policy_sha256]
        )
    return {
        "Label": label,
        "ProgramArguments": args,
        "WorkingDirectory": str(logs),
        "RunAtLoad": False,
        "KeepAlive": False,
        "ProcessType": "Background",
        "Umask": 0o077,
        "StandardOutPath": str(stdout),
        "StandardErrorPath": str(stderr),
    }


def publish(output, config):
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(output.suffix == ".plist", "plist_destination_required")
    require(not os.path.lexists(output), "plist_destination_exists")
    with tempfile.TemporaryDirectory(prefix=".paper-launchd-", dir=output.parent) as temp:
        staged = Path(temp) / "agent.plist"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            plistlib.dump(config, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(staged, output)
    recovery.fsync_directory(output.parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    recovery.add_session_arguments(parser)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--poll-seconds", type=int, default=300)
    parser.add_argument("--storage-policy", type=Path)
    parser.add_argument("--storage-policy-sha256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        session = recovery.cli_session(args)
        config = build_config(
            session,
            args.template,
            args.evidence,
            args.backup_dir,
            args.checkpoint_dir,
            args.log_dir,
            poll_seconds=args.poll_seconds,
            storage_policy_path=args.storage_policy,
            storage_policy_sha256=args.storage_policy_sha256,
        )
        output = args.output.parent.resolve(strict=True) / args.output.name
        for directory in (
            session.directory,
            args.backup_dir.resolve(strict=True),
            args.checkpoint_dir.resolve(strict=True),
            args.log_dir.resolve(strict=True),
        ):
            require(not output.is_relative_to(directory), "plist_overlaps_state")
        publish(output, config)
        print(
            archive.canonical(
                {
                    "mode": "local_paper_launchd_export",
                    "label": config["Label"],
                    "service_installed": False,
                    "service_started": False,
                    "storage_policy_pinned": args.storage_policy is not None,
                    "live_orders_enabled": False,
                    "safe_to_submit": False,
                }
            )
        )
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Paper LaunchAgent export refused; no service was started.\n")


if __name__ == "__main__":
    raise SystemExit(main())
