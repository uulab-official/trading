"""Prepare a new local paper-only workspace, without starting any process.

The operator supplies an already reviewed template, executable, their
independently retained digests, and an explicit start and storage mode.
No market collection, strategy selection, credentials or trading occurs.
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

MANIFEST = "PREPARED.json"


def require(condition, reason):
    supervisor.require(condition, reason)


def read_template(path, expected_sha):
    """Read, hash and parse the same bounded regular-file bytes."""
    expected_sha = soak.digest_text(expected_sha)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "unsafe_workspace_template",
        )
        require(0 < info.st_size <= archive.MAX_BODY, "invalid_workspace_template_size")
        raw = handle.read(archive.MAX_BODY + 1)
        require(len(raw) == info.st_size, "workspace_template_changed")
    require(hashlib.sha256(raw).hexdigest() == expected_sha, "workspace_template_digest_mismatch")
    value = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(
        isinstance(value, dict)
        and type(value.get("version")) is int
        and value["version"] == 1
        and value.get("bars") == [],
        "workspace_requires_empty_template",
    )
    return raw, value


MAX_BINARY_BYTES = 128 * 1024 * 1024


def binary_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def verify_binary(path, expected_sha):
    """Pin external executable bytes, including Cargo's legitimate hardlinks.

    The single-link requirement still applies to mutable workspace files.
    A hardlinked executable is trusted only for this bounded observation,
    not as an immutable artifact or an execution authorization.
    """
    path = Path(path)
    expected_sha = soak.digest_text(expected_sha)
    require(path == path.resolve(strict=True), "workspace_binary_path_changed")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink >= 1
            and 0 < info.st_size <= MAX_BINARY_BYTES
            and os.access(path, os.X_OK),
            "invalid_workspace_binary",
        )
        identity = binary_identity(info)
        digest = hashlib.sha256()
        size = 0
        while block := handle.read(1024 * 1024):
            size += len(block)
            require(size <= MAX_BINARY_BYTES, "oversized_workspace_binary")
            digest.update(block)
        require(
            size == info.st_size
            and identity == binary_identity(os.fstat(handle.fileno()))
            and identity == binary_identity(path.lstat()),
            "workspace_binary_changed_during_read",
        )
    require(digest.hexdigest() == expected_sha, "workspace_binary_digest_mismatch")
    return identity


def private_directory(path):
    path = Path(path)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
        "workspace_retention_directory_must_be_private",
    )
    return path.resolve(strict=True)


def disjoint(left, right):
    return not left.is_relative_to(right) and not right.is_relative_to(left)


def check_inputs(destination, template, binary, backup_dir, checkpoint_dir):
    destination = Path(destination)
    require(destination.name not in ("", ".", ".."), "invalid_workspace_destination")
    destination = destination.parent.resolve(strict=True) / destination.name
    require(not os.path.lexists(destination), "workspace_destination_exists")
    backups = private_directory(backup_dir)
    checkpoints = private_directory(checkpoint_dir)
    for left, right in (
        (destination, backups),
        (destination, checkpoints),
        (backups, checkpoints),
    ):
        require(disjoint(left, right), "workspace_retention_paths_overlap")
    for source in (template, binary):
        require(
            all(
                not source.is_relative_to(directory)
                for directory in (destination, backups, checkpoints)
            ),
            "workspace_input_overlaps_state",
        )
    return destination, backups, checkpoints


def prepare(
    destination,
    template,
    expected_template,
    binary,
    expected_binary,
    backup_dir,
    checkpoint_dir,
    *,
    start_ms,
    storage,
    max_failures=3,
    clock=archive.now_ms,
):
    require(storage in ("sqlite", "partitioned"), "invalid_workspace_storage")
    template = supervisor.regular(template)
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_paper_binary")
    expected_binary = soak.digest_text(expected_binary)
    raw, config = read_template(template, expected_template)
    original_binary = verify_binary(binary, expected_binary)
    destination, backups, checkpoints = check_inputs(
        destination, template, binary, backup_dir, checkpoint_dir
    )
    market = config["market"]
    account = config["account"]
    symbol = market["base_asset"] + account["quote_asset"]
    interval = config["timeframe"]
    identity = archive.config(symbol, interval, start_ms, max_failures)
    archive.scenario_from_template(identity, [], config)
    now = soak.integer(clock(), 1)
    step = archive.INTERVALS[interval]
    target = (now - archive.CLOSE_GRACE_MS) // step * step - step
    warmup = soak.integer(config["warmup_bars"])
    count = (target - start_ms) // step + 1
    require(count >= max(2, warmup + 1), "insufficient_initial_closed_bars")
    session = supervisor.Session(
        archive_path=destination / "archive.sqlite",
        directory=destination / "accounts",
        binary=binary,
        template=config,
        start_ms=start_ms,
        max_failures=max_failures,
        partitioned=storage == "partitioned",
    )
    extra = (soak.DURATION_MS + step - 1) // step + 1
    require(
        count + extra <= supervisor.bar_capacity(session)
        and 1 + (count + extra) * soak.MAX_EVENTS_PER_BAR <= supervisor.event_capacity(session)
        and count + extra <= archive.MAX_ROWS,
        "insufficient_pilot_capacity",
    )
    pinned = soak.configuration(session)
    require(pinned["binary_sha256"] == expected_binary, "workspace_binary_digest_mismatch")

    # No existing workspace or retention directory is overwritten. A failed
    # preparation intentionally retains the partial destination for review.
    destination.mkdir(mode=0o700)
    accounts = destination / "accounts"
    accounts.mkdir(mode=0o700)
    copied = destination / "template.json"
    fd = os.open(copied, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    archive.create(session.archive_path, symbol, interval, start_ms, max_failures)
    evidence = destination / "pilot.sqlite"
    actual = supervisor.make_session(
        session.archive_path,
        accounts,
        binary,
        copied,
        start_ms,
        max_failures,
        partitioned=session.partitioned,
    )
    require(soak.configuration(actual) == pinned, "workspace_configuration_changed")
    require(
        recovery.sha_file(copied, archive.MAX_BODY)["sha256"] == expected_template,
        "workspace_template_digest_mismatch",
    )
    # The preparation receipt binds one clock observation, including capacity.
    # A later verifier independently recomputes current capacity.
    preflight = pilot.preflight(
        actual, evidence, backups, checkpoints, initialize=True, clock=lambda: now
    )
    require(
        preflight["configuration_checks_pass"] is True
        and preflight["market_request_performed"] is False
        and preflight["startup_authorized"] is False
        and preflight["configuration_sha256"] == archive.digest("paper-pilot-operator-v1", pinned),
        "workspace_preflight_refused",
    )
    public = archive.status(actual.archive_path, clock=lambda: now)
    require(
        public["identity"] == identity
        and public["count"] == 0
        and public["status"] == "initializing",
        "workspace_archive_not_empty",
    )
    require(
        not any(accounts.iterdir())
        and not os.path.lexists(evidence)
        and not os.path.lexists(actual.state_path),
        "workspace_not_empty",
    )
    args = [
        "--archive",
        str(actual.archive_path),
        "--template",
        str(copied),
        "--binary",
        str(binary),
        "--session-dir",
        str(accounts),
        "--start-open-ms",
        str(start_ms),
        "--max-failures",
        str(max_failures),
        "--evidence",
        str(evidence),
        "--backup-dir",
        str(backups),
        "--checkpoint-dir",
        str(checkpoints),
        "--initialize",
    ]
    if actual.partitioned:
        args.append("--partitioned")
    result = {
        "version": 1,
        "mode": "local_paper_workspace_prepared",
        "prepared_at_ms": now,
        "template_sha256": expected_template,
        "binary_sha256": expected_binary,
        "configuration_sha256": preflight["configuration_sha256"],
        "archive_genesis_sha256": public["head_sha256"],
        "symbol": symbol,
        "interval": interval,
        "storage": storage,
        "capacity_plan": preflight["capacity_plan"],
        "preflight_argv": ["--preflight", *args],
        "retention_failure_domains_verified": False,
        "storage_headroom_verified": False,
        "strategy_economic_validation_performed": False,
        "market_request_performed": False,
        "worker_started": False,
        "startup_authorized": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
    }
    require(
        verify_binary(binary, expected_binary) == original_binary,
        "workspace_binary_changed_during_preparation",
    )
    recovery.fsync_tree_directories(destination)
    recovery.publish_json_exclusive(destination / MANIFEST, result)
    recovery.fsync_directory(destination.parent)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--expected-template-sha256", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--expected-binary-sha256", required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--start-open-ms", type=int, required=True)
    parser.add_argument("--storage", choices=("sqlite", "partitioned"), required=True)
    parser.add_argument("--max-failures", type=int, default=3)
    args = parser.parse_args(argv)
    try:
        result = prepare(
            args.destination,
            args.template,
            args.expected_template_sha256,
            args.binary,
            args.expected_binary_sha256,
            args.backup_dir,
            args.checkpoint_dir,
            start_ms=args.start_open_ms,
            storage=args.storage,
            max_failures=args.max_failures,
        )
        print(archive.canonical(result))
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError, AttributeError):
        print(
            "Paper workspace preparation refused; preserve any partial destination.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
