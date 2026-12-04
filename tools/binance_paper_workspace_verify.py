"""Verify a pristine, digest-pinned PAPER workspace without starting a worker.

Only trusted, quiescent local storage is supported. This is a point-in-time
preparation review, not an owner lock or permission to collect or trade.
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
from tools import binance_paper_soak as soak
from tools import binance_paper_storage_guard as storage_guard
from tools import binance_paper_workspace as workspace
from tools import binance_public_archive as archive

MAX_MANIFEST = 64 * 1024
MAX_EMPTY_DATABASE = 16 * 1024 * 1024
OPTIONS = (
    "--archive",
    "--template",
    "--binary",
    "--session-dir",
    "--start-open-ms",
    "--max-failures",
    "--evidence",
    "--backup-dir",
    "--checkpoint-dir",
)
FALSE_FLAGS = (
    "retention_failure_domains_verified",
    "storage_headroom_verified",
    "strategy_economic_validation_performed",
    "market_request_performed",
    "worker_started",
    "startup_authorized",
    "live_orders_enabled",
    "safe_to_submit",
)


def require(condition, reason):
    supervisor.require(condition, reason)


def identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def private_file(path, maximum, *, empty=False):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_mode & 0o077 == 0
        and info.st_nlink == 1
        and (0 if empty else 1) <= info.st_size <= maximum,
        "unsafe_prepared_workspace_file",
    )
    return info


def manifest_at(path, expected):
    expected = soak.digest_text(expected)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        before = private_file(path, MAX_MANIFEST)
        require(identity(info) == identity(before), "workspace_manifest_changed")
        raw = handle.read(MAX_MANIFEST + 1)
        require(
            len(raw) == info.st_size
            and identity(info) == identity(os.fstat(handle.fileno()))
            and identity(info) == identity(path.lstat()),
            "workspace_manifest_changed",
        )
    require(hashlib.sha256(raw).hexdigest() == expected, "workspace_manifest_digest_mismatch")
    value = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "version",
            "mode",
            "prepared_at_ms",
            "template_sha256",
            "binary_sha256",
            "configuration_sha256",
            "archive_genesis_sha256",
            "symbol",
            "interval",
            "storage",
            "capacity_plan",
            "preflight_argv",
            *FALSE_FLAGS,
        }
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == "local_paper_workspace_prepared"
        and archive.canonical(value).encode("ascii") == raw,
        "invalid_prepared_workspace_manifest",
    )
    for key in FALSE_FLAGS:
        require(value[key] is False, "unsafe_prepared_workspace_flag")
    for key in (
        "template_sha256",
        "binary_sha256",
        "configuration_sha256",
        "archive_genesis_sha256",
    ):
        soak.digest_text(value[key])
    return value


def settings(root, record):
    """Decode only the exact preparation contract; never execute stored argv."""
    argv = record["preflight_argv"]
    storage = record["storage"]
    require(storage in ("sqlite", "partitioned"), "invalid_workspace_storage")
    tail = ["--initialize", "--partitioned"] if storage == "partitioned" else ["--initialize"]
    size = 1 + 2 * len(OPTIONS)
    require(
        isinstance(argv, list)
        and len(argv) == size + len(tail)
        and all(isinstance(item, str) and item and "\x00" not in item for item in argv)
        and argv[0] == "--preflight"
        and argv[1:size:2] == list(OPTIONS)
        and argv[size:] == tail,
        "invalid_workspace_preflight_arguments",
    )
    values = dict(zip(OPTIONS, argv[2:size:2]))
    for flag, name in (
        ("--archive", "archive.sqlite"),
        ("--template", "template.json"),
        ("--session-dir", "accounts"),
        ("--evidence", "pilot.sqlite"),
    ):
        require(values[flag] == str(root / name), "workspace_path_changed")
    for flag in ("--binary", "--backup-dir", "--checkpoint-dir"):
        path = Path(values[flag])
        require(path.is_absolute() and path == path.resolve(strict=True), "workspace_path_changed")
    for flag in ("--start-open-ms", "--max-failures"):
        value = values[flag]
        require(
            value.isascii() and value.isdecimal() and len(value) <= 16,
            "invalid_workspace_integer",
        )
        require(str(int(value)) == value, "invalid_workspace_integer")
    return values


def pristine_members(root):
    """Refuse all runtime artifacts except SQLite's harmless empty WAL/SHM."""
    required = {"accounts", "archive.sqlite", "template.json", workspace.MANIFEST}
    optional = {"archive.sqlite-wal", "archive.sqlite-shm"}
    names = {path.name for path in root.iterdir()}
    require(required <= names <= required | optional, "workspace_not_pristine")
    accounts = root / "accounts"
    workspace.private_directory(accounts)
    require(not any(accounts.iterdir()), "workspace_accounts_not_empty")
    files = {
        "archive.sqlite": (MAX_EMPTY_DATABASE, False),
        "template.json": (archive.MAX_BODY, False),
        workspace.MANIFEST: (MAX_MANIFEST, False),
        "archive.sqlite-wal": (0, True),
        "archive.sqlite-shm": (128 * 1024, True),
    }
    result = {
        name: identity(private_file(root / name, maximum, empty=empty))
        for name, (maximum, empty) in files.items()
        if name in names
    }
    require(
        "archive.sqlite-shm" not in names or "archive.sqlite-wal" in names,
        "orphaned_workspace_sidecar",
    )
    result["accounts"] = identity(accounts.lstat())
    result["root"] = identity(root.lstat())
    return result


def empty_archive(session, expected_identity, expected_head):
    # The prior member check requires a missing or zero-byte WAL and no
    # rollback journal. Immutable read-only access avoids creating sidecars.
    uri = session.archive_path.as_uri() + "?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only = ON")
        require(
            [row[0] for row in db.execute("PRAGMA quick_check")] == ["ok"],
            "workspace_archive_integrity_refused",
        )
        cfg, meta, last = archive.audit(db)
        require(
            cfg == expected_identity
            and meta["head"] == expected_head
            and meta["count"] == 0
            and meta["status"] == "initializing"
            and meta["failures"] == 0
            and last is None
            and all(
                meta[key] is None for key in ("reason", "server_ms", "target_ms", "last_success_ms")
            ),
            "workspace_archive_not_pristine",
        )
    finally:
        db.close()


def capacity_at(session, now):
    step = archive.INTERVALS[session.template["timeframe"]]
    target = (now - archive.CLOSE_GRACE_MS) // step * step - step
    count = (target - session.start_ms) // step + 1
    warmup = soak.integer(session.template["warmup_bars"])
    extra = (soak.DURATION_MS + step - 1) // step + 1
    require(count >= max(2, warmup + 1), "insufficient_initial_closed_bars")
    require(
        count + extra <= supervisor.bar_capacity(session)
        and 1 + (count + extra) * soak.MAX_EVENTS_PER_BAR <= supervisor.event_capacity(session)
        and count + extra <= archive.MAX_ROWS,
        "insufficient_pilot_capacity",
    )
    return {"initial_bars": count, "additional_bars_budget": extra}


def verify(
    root,
    expected_manifest,
    *,
    storage_policy_path=None,
    storage_policy_sha256=None,
    clock=archive.now_ms,
):
    require(
        (storage_policy_path is None) == (storage_policy_sha256 is None),
        "workspace_storage_policy_pair_required",
    )
    root = workspace.private_directory(root)
    before = pristine_members(root)
    record = manifest_at(root / workspace.MANIFEST, expected_manifest)
    values = settings(root, record)
    backups = workspace.private_directory(values["--backup-dir"])
    checkpoints = workspace.private_directory(values["--checkpoint-dir"])
    binary = Path(values["--binary"])
    original_binary = workspace.verify_binary(binary, record["binary_sha256"])
    for left, right in ((root, backups), (root, checkpoints), (backups, checkpoints)):
        require(workspace.disjoint(left, right), "workspace_retention_paths_overlap")
    require(
        all(not binary.is_relative_to(path) for path in (root, backups, checkpoints)),
        "workspace_binary_overlaps_state",
    )
    raw, config = workspace.read_template(root / "template.json", record["template_sha256"])
    session = supervisor.make_session(
        root / "archive.sqlite",
        root / "accounts",
        binary,
        root / "template.json",
        int(values["--start-open-ms"]),
        int(values["--max-failures"]),
        partitioned=record["storage"] == "partitioned",
    )
    pinned = soak.configuration(session)
    require(session.template == config, "workspace_template_changed")
    require(
        pinned["binary_sha256"] == record["binary_sha256"]
        and archive.digest("paper-pilot-operator-v1", pinned) == record["configuration_sha256"],
        "workspace_configuration_changed",
    )
    expected_identity = archive.config(
        config["market"]["base_asset"] + config["account"]["quote_asset"],
        config["timeframe"],
        session.start_ms,
        session.max_failures,
    )
    archive.scenario_from_template(expected_identity, [], config)
    require(
        record["symbol"] == expected_identity["symbol"]
        and record["interval"] == expected_identity["interval"]
        and record["archive_genesis_sha256"]
        == archive.digest("archive-genesis", expected_identity),
        "workspace_archive_identity_mismatch",
    )
    evidence, _, anchors, _ = pilot.validate_paths(
        session, root / "pilot.sqlite", backups, checkpoints
    )
    archive.new_archive_path(evidence)
    require(not os.path.lexists(anchors), "workspace_receipts_already_exist")
    empty_archive(session, expected_identity, record["archive_genesis_sha256"])
    now = soak.integer(clock(), soak.integer(record["prepared_at_ms"], 1))
    historical_capacity = capacity_at(session, record["prepared_at_ms"])
    require(
        archive.canonical(record["capacity_plan"]) == archive.canonical(historical_capacity),
        "workspace_preparation_capacity_mismatch",
    )
    capacity = capacity_at(session, now)
    storage = None
    if storage_policy_path is not None:
        policy_path = Path(storage_policy_path)
        require(
            not policy_path.is_symlink(),
            "unsafe_workspace_storage_policy",
        )
        policy_path = policy_path.resolve(strict=True)
        require(
            all(
                not policy_path.is_relative_to(path)
                for path in (root, backups, checkpoints)
            )
            and policy_path != binary,
            "workspace_storage_policy_overlaps_inputs",
        )
        policy = storage_guard.load_policy(policy_path, storage_policy_sha256)
        paths = storage_guard.locations(session, evidence, backups, checkpoints)
        devices_before = {role: path.stat().st_dev for role, path in paths.items()}
        storage = storage_guard.inspect(policy, paths)
        require(
            policy == storage_guard.load_policy(policy_path, storage_policy_sha256)
            and devices_before == {role: path.stat().st_dev for role, path in paths.items()},
            "workspace_storage_changed_during_verification",
        )
    require(
        soak.configuration(session) == pinned
        and workspace.verify_binary(binary, record["binary_sha256"]) == original_binary
        and workspace.read_template(root / "template.json", record["template_sha256"])[0] == raw
        and manifest_at(root / workspace.MANIFEST, expected_manifest) == record
        and pristine_members(root) == before
        and not os.path.lexists(anchors),
        "workspace_changed_during_verification",
    )
    return {
        "version": 1,
        "mode": "local_paper_workspace_verification",
        "manifest_sha256": expected_manifest,
        "configuration_sha256": record["configuration_sha256"],
        "archive_genesis_sha256": record["archive_genesis_sha256"],
        "verified_at_ms": now,
        "prepared_inputs_match": True,
        "archive_empty_verified": True,
        "capacity_plan": capacity,
        "owner_locks_verified": False,
        "atomic_snapshot": False,
        **{flag: False for flag in FALSE_FLAGS},
        "storage_headroom_verified": storage is not None and storage["headroom_sufficient"],
        "storage_policy_sha256": storage_policy_sha256,
        "storage_headroom": storage,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--storage-policy", type=Path)
    parser.add_argument("--storage-policy-sha256")
    args = parser.parse_args(argv)
    try:
        result = verify(
            args.workspace,
            args.expected_manifest_sha256,
            storage_policy_path=args.storage_policy,
            storage_policy_sha256=args.storage_policy_sha256,
        )
        print(archive.canonical(result))
        if args.storage_policy is not None and not result["storage_headroom_verified"]:
            return 2
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError, AttributeError):
        print("Prepared paper workspace verification refused.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
