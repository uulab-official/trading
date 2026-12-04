"""Read-only storage headroom checks for an operator-supervised PAPER pilot.

Budgets are explicit operator-selected free-space floors, not forecasts,
allocations, quotas, or proof that a 14-day run can complete.
"""

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_public_archive as archive

MIB = 1024 * 1024
MAX_POLICY_BYTES = 8192
MAX_FREE_MIB = 1_048_576
MAX_FREE_INODES = 10_000_000
ROLES = (
    "market_archive",
    "paper_accounts",
    "supervisor_state",
    "pilot_evidence",
    "backups",
    "checkpoints",
    "scratch",
)


def require(condition, reason):
    supervisor.require(condition, reason)


def positive_integer(value, maximum):
    require(type(value) is int and 1 <= value <= maximum, "invalid_storage_budget")
    return value


def validate_policy(value):
    require(
        isinstance(value, dict)
        and set(value) == {"version", "mode", "roles"}
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == "paper_storage_budget",
        "invalid_storage_policy",
    )
    roles = value["roles"]
    require(isinstance(roles, dict) and set(roles) == set(ROLES), "invalid_storage_roles")
    for role in ROLES:
        row = roles[role]
        require(
            isinstance(row, dict) and set(row) == {"free_mib", "free_inodes"},
            "invalid_storage_role_budget",
        )
        positive_integer(row["free_mib"], MAX_FREE_MIB)
        positive_integer(row["free_inodes"], MAX_FREE_INODES)
    return value


def policy_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def load_policy(path, expected_sha):
    """Bind the exact bounded bytes before parsing; do not follow a symlink."""
    require(
        isinstance(expected_sha, str) and supervisor.DIGEST.fullmatch(expected_sha),
        "invalid_storage_policy_digest",
    )
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "unsafe_storage_policy_file",
        )
        require(0 < info.st_size <= MAX_POLICY_BYTES, "invalid_storage_policy_size")
        raw = handle.read(MAX_POLICY_BYTES + 1)
        require(
            len(raw) == info.st_size
            and policy_identity(info) == policy_identity(os.fstat(handle.fileno()))
            and policy_identity(info) == policy_identity(path.lstat()),
            "storage_policy_changed",
        )
        require(hashlib.sha256(raw).hexdigest() == expected_sha, "storage_policy_digest_mismatch")
    return validate_policy(json.loads(raw, object_pairs_hook=archive.unique_object))


def locations(session, evidence, backups, checkpoints):
    # Existing individually mounted files would otherwise be measured on
    # their parent filesystem, which is not where their contents reside.
    for path in (session.archive_path, session.state_path, Path(evidence)):
        if os.path.lexists(path):
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode), "unsafe_storage_state_file")
            require(info.st_dev == path.parent.stat().st_dev, "mounted_storage_state_file")
    return {
        "market_archive": session.archive_path.parent,
        "paper_accounts": session.directory,
        "supervisor_state": session.state_path.parent,
        "pilot_evidence": Path(evidence).parent,
        "backups": Path(backups),
        "checkpoints": Path(checkpoints),
        "scratch": Path(tempfile.gettempdir()),
    }


def directory_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


def filesystem(path):
    """Measure an opened directory, refusing observed path replacements."""
    path = Path(path).resolve(strict=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode), "storage_location_not_directory")
    original = directory_identity(info)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(
            directory_identity(os.fstat(fd)) == original,
            "storage_directory_changed",
        )
        require(os.access(path, os.W_OK | os.X_OK), "storage_location_not_writable")
        usage = os.statvfs(fd)
        require(not usage.f_flag & os.ST_RDONLY, "storage_location_readonly")
        require(
            usage.f_frsize > 0 and usage.f_bavail >= 0 and usage.f_favail >= 0,
            "storage_capacity_unavailable",
        )
        # Unknown inode counts are not unlimited capacity.
        require(usage.f_files > 0, "storage_inode_capacity_unavailable")
        require(
            directory_identity(os.fstat(fd)) == original
            and directory_identity(path.lstat()) == original
            and os.access(path, os.W_OK | os.X_OK),
            "storage_directory_changed",
        )
        return {
            "device": info.st_dev,
            "available_bytes": usage.f_bavail * usage.f_frsize,
            "available_inodes": usage.f_favail,
        }
    finally:
        os.close(fd)


def inspect(policy, paths, *, probe=filesystem):
    """Aggregate simultaneous role floors by filesystem; no double counting."""
    policy = validate_policy(policy)
    require(set(paths) == set(ROLES), "invalid_storage_locations")
    groups = {}
    for role in ROLES:
        measured = probe(paths[role])
        device = measured["device"]
        available_bytes = measured["available_bytes"]
        available_inodes = measured["available_inodes"]
        require(
            type(device) is int
            and device >= 0
            and type(available_bytes) is int
            and available_bytes >= 0
            and type(available_inodes) is int
            and available_inodes >= 0,
            "storage_capacity_unavailable",
        )
        required = policy["roles"][role]
        if device not in groups:
            groups[device] = {
                "roles": [],
                "required_bytes": 0,
                "required_inodes": 0,
                "available_bytes": available_bytes,
                "available_inodes": available_inodes,
            }
        group = groups[device]
        group["roles"].append(role)
        group["required_bytes"] += required["free_mib"] * MIB
        group["required_inodes"] += required["free_inodes"]
        group["available_bytes"] = min(group["available_bytes"], available_bytes)
        group["available_inodes"] = min(group["available_inodes"], available_inodes)
    rows = []
    for group in groups.values():
        group["bytes_sufficient"] = group["available_bytes"] >= group["required_bytes"]
        group["inodes_sufficient"] = group["available_inodes"] >= group["required_inodes"]
        rows.append(group)
    return {
        "mode": "paper_storage_headroom_check",
        "normalized_policy_sha256": archive.digest("paper-storage-policy-v1", policy),
        "headroom_sufficient": all(
            row["bytes_sufficient"] and row["inodes_sufficient"] for row in rows
        ),
        "filesystem_groups": rows,
        "space_reserved": False,
        "failure_domains_verified": False,
        "full_pilot_capacity_proven": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
    }


def check(session, evidence, backups, checkpoints, policy):
    return inspect(policy, locations(session, evidence, backups, checkpoints))
