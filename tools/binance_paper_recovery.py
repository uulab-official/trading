"""Verified, portable backup and isolated restore of a closed-bar paper session.

All data is local. Executable access is limited to paper-forward audit-only and explicit
paper-partition migration of already accepted simulated events. Never submit orders, contact an exchange, or start a supervisor.
"""

import argparse
import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_public_archive as archive
from tools import paper_partition_files as partition_files

MAX_FILE = 256 * 1024 * 1024
MAX_BUNDLE = 3 * 1024 * 1024 * 1024
BLOCK = 1024 * 1024
MAX_V1_MEMBERS = 12
MAX_MEMBERS = 4 + 8 * (1 + partition_files.MAX_SEGMENTS)
MAX_MANIFEST = 4 * 1024 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
PARTITION_MEMBER = re.compile(
    r"accounts/forward-[A-Za-z0-9_-]{1,32}\.partition/"
    r"(?:catalog\.sqlite|segments/segment-[0-9]{12}-[0-9a-f]{64}\.json)\Z"
)


def require(condition, reason):
    if not condition:
        raise supervisor.SupervisorError(reason)


def sha_file(path, limit):
    path = supervisor.regular(path)
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while block := handle.read(BLOCK):
            size += len(block)
            require(size <= limit, "backup_size_limit")
            digest.update(block)
    return {"size": size, "sha256": digest.hexdigest()}


def checked_copy(source, destination, limit, expected=None):
    """Read once into an exclusive file; check bounds and digest during copying."""
    source = supervisor.regular(source)
    with source.open("rb") as src:
        return copy_stream(src, destination, limit, expected)


def copy_stream(source, destination, limit, expected=None):
    digest = hashlib.sha256()
    size = 0
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output:
        while block := source.read(BLOCK):
            size += len(block)
            require(size <= limit, "backup_size_limit")
            output.write(block)
            digest.update(block)
        output.flush()
        os.fsync(output.fileno())
    actual = {"size": size, "sha256": digest.hexdigest()}
    if expected is not None:
        require(actual == expected, "backup_member_digest_mismatch")
    return actual


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    raw = archive.canonical(value).encode("ascii")
    require(len(raw) <= supervisor.MAX_REPORT_BYTES, "backup_json_size_limit")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())


def strategy_files(template):
    ids = [item["id"] for item in template["strategies"]]
    require(
        1 <= len(ids) <= 8
        and all(isinstance(item, str) and IDENTIFIER.fullmatch(item) for item in ids)
        and len({item.lower() for item in ids}) == len(ids),
        "invalid_backup_strategy_identity",
    )
    return [f"accounts/forward-{item}.sqlite" for item in ids]


def snapshot_account(path, destination, *, partitioned=False):
    """Native SQLite backup, including committed WAL content."""
    with archive.connection(path, readonly=True) as source:
        source.execute("BEGIN")
        # Establish a read snapshot before copying.
        table = "partition_meta" if partitioned else "paper_meta"
        source.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        archive.reserve_file(destination)
        with archive.connection(destination) as target:
            source.backup(target)
            require(
                target.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete",
                "backup_not_standalone",
            )
            require(
                target.execute("PRAGMA quick_check").fetchall()[0][0] == "ok",
                "backup_sqlite_check_failed",
            )
    with destination.open("rb") as handle:
        os.fsync(handle.fileno())


def partition_roots(template):
    return [name.removesuffix(".sqlite") + ".partition" for name in strategy_files(template)]


def partition_checkpoints(template, report):
    roots = partition_roots(template)
    accounts = report["accounts"]
    require(
        [item["strategy_id"] for item in accounts]
        == [item["id"] for item in template["strategies"]],
        "partition_strategy_set_mismatch",
    )
    return list(zip(roots, (item["checkpoint"] for item in accounts)))


def snapshot_partition(source, destination, checkpoint):
    """Only referenced immutable segment files are copied, not orphan files."""
    partition_files.check_head(source, checkpoint)
    destination.mkdir(mode=0o700)
    (destination / "segments").mkdir(mode=0o700)
    snapshot_account(source / "catalog.sqlite", destination / "catalog.sqlite", partitioned=True)
    members = partition_files.committed_members(destination, checkpoint)
    for name, evidence in members.items():
        checked_copy(
            source / "segments" / name,
            destination / "segments" / name,
            partition_files.MAX_SEGMENT_BYTES,
            evidence,
        )
    partition_files.check_head(destination, checkpoint)
    fsync_directory(destination / "segments")
    fsync_directory(destination)
    return ["catalog.sqlite", *(f"segments/{name}" for name in members)]


def expected_members(data, template, report, partitioned):
    members = {"archive.sqlite", "template.json", "report.json"}
    if not partitioned:
        return members | set(strategy_files(template))
    for root, checkpoint in partition_checkpoints(template, report):
        members.add(f"{root}/catalog.sqlite")
        members.update(
            f"{root}/segments/{name}"
            for name in partition_files.check_head(data / root, checkpoint)
        )
    return members


def prepare_account_directories(data, template, partitioned):
    if partitioned:
        for root in partition_roots(template):
            (data / root / "segments").mkdir(mode=0o700, parents=True, exist_ok=True)


def fsync_tree_directories(data):
    directories = [path for path in data.rglob("*") if path.is_dir()]
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        fsync_directory(path)
    fsync_directory(data)


def historical_envelope(session, report, archive_head=None):
    """Rebuild the reported fixed-start prefix, independent of wall-clock freshness.

    The full archive snapshot may be newer than the last successful paper report.
    Bind both heads, and refuse an archive fork or a missing prefix.
    """
    require(report.get("source") == archive.SOURCE, "invalid_backup_source")
    with archive.connection(session.archive_path, readonly=True) as db:
        db.execute("BEGIN")
        cfg, meta, last = archive.audit(db)
        require(last is not None, "empty_backup_archive")
        if archive_head is not None:
            require(meta["head"] == archive_head, "backup_archive_head_mismatch")
        count = report["input_bar_count"]
        require(
            type(count) is int and 2 <= count <= supervisor.bar_capacity(session),
            "invalid_backup_bar_count",
        )
        step = archive.INTERVALS[cfg["interval"]]
        start = session.start_ms
        end = start + (count - 1) * step
        require(
            start >= cfg["start_ms"] and start % step == 0 and end <= last[0],
            "backup_prefix_outside_archive",
        )
        head = db.execute("SELECT hash FROM bars WHERE open_ms=?", (end,)).fetchone()
        require(
            head is not None and head[0] == report["archive_head_sha256"],
            "backup_archive_prefix_mismatch",
        )
        bars = [
            dict(row)
            for row in db.execute(
                "SELECT open_ms, open, high, low, close, volume FROM bars "
                "WHERE open_ms BETWEEN ? AND ? ORDER BY open_ms",
                (start, end),
            )
        ]
        require(len(bars) == count, "incomplete_backup_prefix")
        envelope = {
            "version": 1,
            "source": archive.SOURCE,
            "source_id": archive.digest("paper-forward-source-v1", cfg),
            "archive_head_sha256": head[0],
            "scenario": archive.scenario_from_template(cfg, bars, session.template),
            "trusted_checkpoints": [item["checkpoint"] for item in report["accounts"]],
        }
        supervisor.verify_report(
            envelope, report, None, partitioned=supervisor.is_partitioned(session)
        )
        return envelope, meta["head"]


def audit_report(session, report, *, archive_head=None, runner=None, trusted_floors=None):
    runner = runner or supervisor.invoke_paper_binary
    envelope, actual_head = historical_envelope(session, report, archive_head)
    if trusted_floors is not None:
        envelope["trusted_checkpoints"] = trusted_floors
    verified = runner(session, envelope, False, audit_only=True)
    supervisor.verify_report(
        envelope, verified, report, partitioned=supervisor.is_partitioned(session)
    )
    require(
        verified["replay"] == report["replay"]
        and [item["checkpoint"] for item in verified["accounts"]]
        == [item["checkpoint"] for item in report["accounts"]],
        "backup_economic_replay_mismatch",
    )
    return actual_head


def session_at(directory, binary, start_ms, max_failures, *, partitioned=False):
    return supervisor.make_session(
        directory / "archive.sqlite",
        directory / "accounts",
        binary,
        directory / "template.json",
        start_ms,
        max_failures,
        partitioned=partitioned,
    )


def pack(directory, destination):
    """Exclusive publication of a complete, fsynced ZIP_STORED file."""
    fd, name = tempfile.mkstemp(prefix=".paper-bundle-", dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w+b") as handle:
            with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_STORED) as output:
                for path in sorted(directory.rglob("*")):
                    if path.is_file():
                        # The staging directory is private and contains only our files.
                        output.write(path, path.relative_to(directory).as_posix())
            handle.flush()
            os.fsync(handle.fileno())
        evidence = sha_file(temporary, MAX_BUNDLE)
        os.link(temporary, destination)  # never replace an existing file
        temporary.unlink()
        fsync_directory(destination.parent)
        return evidence
    finally:
        if temporary.exists():
            temporary.unlink()


def capture_locked(session, destination, *, runner=None):
    """Caller holds the supervisor's owner lock; archive may still be collecting."""
    destination = archive.new_archive_path(destination)
    require(
        not destination.is_relative_to(session.directory)
        and destination
        not in (session.archive_path, session.state_path, session.lock_path, session.stop_path),
        "backup_path_overlap",
    )
    state = supervisor.read_state(session)
    report = state["last_report"]
    require(report is not None, "no_successful_paper_report")
    partitioned = supervisor.is_partitioned(session)
    files = []
    with tempfile.TemporaryDirectory(prefix="paper-bundle-staging-") as temp:
        staging = Path(temp)
        (staging / "accounts").mkdir(mode=0o700)
        archive.backup(session.archive_path, staging / "archive.sqlite")
        write_json(staging / "template.json", session.template)
        write_json(staging / "report.json", report)
        if partitioned:
            for root, checkpoint in partition_checkpoints(session.template, report):
                files.extend(
                    f"{root}/{name}"
                    for name in snapshot_partition(
                        session.directory / Path(root).name, staging / root, checkpoint
                    )
                )
        else:
            files = strategy_files(session.template)
            for name in files:
                snapshot_account(session.directory / Path(name).name, staging / name)
        copy = session_at(
            staging, session.binary, session.start_ms, session.max_failures, partitioned=partitioned
        )
        head = audit_report(copy, report, runner=runner)
        # SQLite read-only audit may need sidecars. Bundle only named, standalone
        # snapshots and refuse any unexpected staging files.
        members = ["archive.sqlite", "template.json", "report.json", *files]
        require(
            {p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()}
            == set(members),
            "unexpected_backup_staging_file",
        )
        manifest = {
            "version": 2 if partitioned else 1,
            "mode": "paper_recovery_bundle",
            "live_orders_enabled": False,
            "start_ms": session.start_ms,
            "max_failures": session.max_failures,
            "archive_head_sha256": head,
            "report_archive_head_sha256": report["archive_head_sha256"],
            "session_sha256": report["session_sha256"],
            "original_status": state["status"],
            "original_failures": state["consecutive_failures"],
            "last_success_ms": state["last_success_ms"],
            "files": {name: sha_file(staging / name, MAX_FILE) for name in members},
        }
        if partitioned:
            manifest["storage"] = "partitioned"
        require(
            sum(item["size"] for item in manifest["files"].values()) <= MAX_BUNDLE,
            "backup_size_limit",
        )
        write_json(staging / "manifest.json", manifest)
        evidence = pack(staging, destination)
        return {
            "mode": "paper_recovery_bundle",
            "live_orders_enabled": False,
            "bundle": str(destination),
            "bundle_sha256": evidence["sha256"],
            "report_sha256": manifest["files"]["report.json"]["sha256"],
            "archive_head_sha256": head,
            "session_sha256": manifest["session_sha256"],
        }


def capture(session, destination, *, runner=None):
    with supervisor.owner(session):
        return capture_locked(session, destination, runner=runner)


def backup_directories(session, backup_dir, checkpoint_dir):
    directories = []
    for path in (backup_dir, checkpoint_dir):
        path = Path(path)
        require(path.is_dir() and not path.is_symlink(), "invalid_backup_directory")
        directory = path.resolve(strict=True)
        require(
            not directory.is_relative_to(session.directory)
            and not session.directory.is_relative_to(directory)
            and not session.archive_path.is_relative_to(directory),
            "backup_directory_overlaps_session",
        )
        directories.append(directory)
    left, right = directories
    require(
        not left.is_relative_to(right) and not right.is_relative_to(left),
        "checkpoint_directory_must_be_separate",
    )
    return left, right


def publish_json_exclusive(destination, value):
    with tempfile.TemporaryDirectory(prefix=".receipt-", dir=destination.parent) as temp:
        candidate = Path(temp) / "receipt.json"
        write_json(candidate, value)
        os.link(candidate, destination)
        candidate.unlink()
        fsync_directory(destination.parent)


def daily_backup_locked(session, backup_dir, checkpoint_dir, *, runner=None):
    """One independently anchored backup per successful report's UTC day.

    Caller holds the session lock. Never silently replace an orphaned bundle
    or receipt. Existing pairs are reverified before being reused on restart.
    """
    backup_dir, checkpoint_dir = backup_directories(session, backup_dir, checkpoint_dir)
    state = supervisor.read_state(session)
    require(
        state["status"] == "paper_current"
        and not os.path.lexists(session.stop_path)
        and not archive.stop_requested(session.archive_path),
        "paper_session_not_current",
    )
    report = state["last_report"]
    require(report is not None, "no_successful_paper_report")
    session_id = report["session_sha256"]
    require(
        isinstance(session_id, str) and supervisor.DIGEST.fullmatch(session_id),
        "invalid_session_digest",
    )
    day = state["last_success_ms"] // 86_400_000
    kind = "partitioned-" if supervisor.is_partitioned(session) else ""
    name = f"paper-{kind}{session_id}-{day}"
    bundle = backup_dir / f"{name}.zip"
    checkpoint = checkpoint_dir / f"{name}.json"
    bundle_exists = os.path.lexists(bundle)
    receipt_exists = os.path.lexists(checkpoint)
    require(bundle_exists == receipt_exists, "incomplete_daily_backup_pair")
    if receipt_exists:
        receipt = supervisor.load_json(supervisor.regular(checkpoint))
        require(
            receipt.get("mode") == "paper_daily_backup"
            and receipt.get("version") == 1
            and receipt.get("session_sha256") == session_id
            and receipt.get("utc_day") == day
            and receipt.get("bundle_name") == bundle.name
            and receipt.get("live_orders_enabled") is False,
            "invalid_daily_backup_receipt",
        )
        with tempfile.TemporaryDirectory(prefix="paper-daily-verify-") as temp:
            data, manifest = unpack(bundle, receipt["bundle_sha256"], Path(temp))
            saved_session, saved = verify_staged(data, manifest, session.binary, runner=runner)
            require(
                supervisor.is_partitioned(saved_session) == supervisor.is_partitioned(session),
                "daily_backup_storage_mismatch",
            )
            require(
                manifest["session_sha256"] == session_id
                and manifest["files"]["report.json"]["sha256"] == receipt["report_sha256"]
                and manifest["archive_head_sha256"] == receipt["archive_head_sha256"],
                "daily_backup_receipt_mismatch",
            )
            # The saved report must still belong to the same source prefix.
            historical_envelope(session, saved)
            require(
                saved["input_bar_count"] <= report["input_bar_count"],
                "daily_backup_ahead_of_report",
            )
            current = {item["strategy_id"]: item["checkpoint"] for item in report["accounts"]}
            for item in saved["accounts"]:
                old_head = item["checkpoint"]["head"]
                new_head = current[item["strategy_id"]]["head"]
                require(
                    old_head["sequence"] <= new_head["sequence"]
                    and (
                        old_head["sequence"] < new_head["sequence"]
                        or old_head["hash"] == new_head["hash"]
                    ),
                    "daily_backup_divergent_head",
                )
                if old_head["sequence"] < new_head["sequence"] and not supervisor.is_partitioned(
                    session
                ):
                    path = session.directory / f"forward-{item['strategy_id']}.sqlite"
                    with archive.connection(path, readonly=True) as db:
                        row = db.execute(
                            "SELECT event_hash FROM paper_events WHERE seq=?",
                            (old_head["sequence"],),
                        ).fetchone()
                        require(
                            row is not None and row[0] == old_head["hash"],
                            "daily_backup_divergent_head",
                        )
            if supervisor.is_partitioned(session):
                audit_report(
                    session,
                    report,
                    runner=runner,
                    trusted_floors=[item["checkpoint"] for item in saved["accounts"]],
                )
        return receipt
    result = capture_locked(session, bundle, runner=runner)
    receipt = {
        "version": 1,
        "mode": "paper_daily_backup",
        "live_orders_enabled": False,
        "utc_day": day,
        "session_sha256": session_id,
        "bundle_name": bundle.name,
        "bundle_sha256": result["bundle_sha256"],
        "report_sha256": result["report_sha256"],
        "archive_head_sha256": result["archive_head_sha256"],
    }
    require(result["session_sha256"] == session_id, "changed_backup_session")
    publish_json_exclusive(checkpoint, receipt)
    return receipt


def validate_manifest(manifest):
    require(
        isinstance(manifest, dict)
        and type(manifest.get("version")) is int
        and manifest["version"] in (1, 2)
        and manifest.get("mode") == "paper_recovery_bundle"
        and manifest.get("live_orders_enabled") is False
        and type(manifest.get("start_ms")) is int
        and manifest["start_ms"] > 0
        and type(manifest.get("max_failures")) is int
        and 1 <= manifest["max_failures"] <= 10
        and manifest.get("original_status") in supervisor.STATUSES
        and type(manifest.get("original_failures")) is int
        and 0 <= manifest["original_failures"] <= manifest["max_failures"]
        and type(manifest.get("last_success_ms")) is int
        and manifest["last_success_ms"] > 0,
        "invalid_bundle_manifest",
    )
    for key in ("archive_head_sha256", "report_archive_head_sha256", "session_sha256"):
        require(
            isinstance(manifest.get(key), str) and supervisor.DIGEST.fullmatch(manifest[key]),
            "invalid_manifest_digest",
        )
    partitioned = manifest["version"] == 2
    require(
        manifest.get("storage") == "partitioned" if partitioned else "storage" not in manifest,
        "invalid_bundle_storage",
    )
    limit = MAX_MEMBERS if partitioned else MAX_V1_MEMBERS
    members = manifest["files"]
    require(
        isinstance(members, dict)
        and 4 <= len(members) < limit
        and {"archive.sqlite", "template.json", "report.json"}.issubset(members),
        "invalid_bundle_members",
    )
    for name, evidence in members.items():
        require(
            name in ("archive.sqlite", "template.json", "report.json")
            or (
                PARTITION_MEMBER.fullmatch(name)
                if partitioned
                else (
                    name.startswith("accounts/forward-")
                    and name.endswith(".sqlite")
                    and IDENTIFIER.fullmatch(name[len("accounts/forward-") : -len(".sqlite")])
                )
            ),
            "unsafe_bundle_member",
        )
        require(
            isinstance(evidence, dict)
            and set(evidence) == {"size", "sha256"}
            and type(evidence["size"]) is int
            and 0 < evidence["size"] <= MAX_FILE
            and isinstance(evidence["sha256"], str)
            and supervisor.DIGEST.fullmatch(evidence["sha256"]),
            "invalid_bundle_member_evidence",
        )
    return members


def unpack(bundle, expected_sha256, staging):
    """Authenticate the bytes against an external digest before ZIP parsing.

    Use a private copy so the input cannot change between validation and reading.
    Only explicitly named, stored regular members are accepted; never extractall.
    """
    require(
        isinstance(expected_sha256, str) and supervisor.DIGEST.fullmatch(expected_sha256),
        "invalid_expected_bundle_digest",
    )
    local = staging / "source.zip"
    evidence = checked_copy(bundle, local, MAX_BUNDLE)
    require(evidence["sha256"] == expected_sha256, "external_bundle_digest_mismatch")
    data = staging / "data"
    data.mkdir(mode=0o700)
    (data / "accounts").mkdir(mode=0o700)
    with zipfile.ZipFile(local) as source:
        entries = source.infolist()
        names = [item.filename for item in entries]
        require(
            5 <= len(names) <= MAX_MEMBERS
            and len(names) == len(set(names))
            and "manifest.json" in names,
            "invalid_zip_members",
        )
        for item in entries:
            require(
                not item.is_dir()
                and stat.S_ISREG(item.external_attr >> 16)
                and item.compress_type == zipfile.ZIP_STORED
                and 0 < item.file_size <= MAX_FILE
                and item.compress_size == item.file_size,
                "invalid_zip_member_type",
            )
        require(sum(item.file_size for item in entries) <= MAX_BUNDLE, "backup_size_limit")
        with source.open("manifest.json") as handle:
            copy_stream(handle, data / "manifest.json", MAX_MANIFEST)
        manifest = supervisor.load_json(data / "manifest.json")
        members = validate_manifest(manifest)
        require(set(names) == set(members) | {"manifest.json"}, "unexpected_zip_members")
        for name, member in members.items():
            require(source.getinfo(name).file_size == member["size"], "backup_member_size_mismatch")
            (data / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with source.open(name) as handle:
                copy_stream(handle, data / name, MAX_FILE, member)
    template = supervisor.load_json(data / "template.json")
    report = supervisor.load_json(data / "report.json")
    partitioned = manifest["version"] == 2
    prepare_account_directories(data, template, partitioned)
    require(
        set(members) == expected_members(data, template, report, partitioned),
        "bundle_strategy_set_mismatch",
    )
    return data, manifest


def verify_staged(data, manifest, binary, *, runner=None):
    session = session_at(
        data,
        binary,
        manifest["start_ms"],
        manifest["max_failures"],
        partitioned=manifest["version"] == 2,
    )
    report = supervisor.load_json(data / "report.json")
    require(
        report["session_sha256"] == manifest["session_sha256"]
        and report["archive_head_sha256"] == manifest["report_archive_head_sha256"],
        "manifest_report_mismatch",
    )
    audit_report(session, report, archive_head=manifest["archive_head_sha256"], runner=runner)
    return session, report


def verify(bundle, expected_sha256, binary, *, runner=None):
    with tempfile.TemporaryDirectory(prefix="paper-bundle-verify-") as temp:
        data, manifest = unpack(bundle, expected_sha256, Path(temp))
        verify_staged(data, manifest, binary, runner=runner)
        return {
            "mode": "paper_recovery_verified",
            "live_orders_enabled": False,
            "bundle_sha256": expected_sha256,
            "session_sha256": manifest["session_sha256"],
            "report_sha256": manifest["files"]["report.json"]["sha256"],
            "archive_head_sha256": manifest["archive_head_sha256"],
        }


def restore(bundle, expected_sha256, binary, destination, *, runner=None, clock=archive.now_ms):
    """Verify first; create a NEW stopped candidate. Never activate either process."""
    destination = Path(destination)
    destination = destination.parent.resolve(strict=True) / destination.name
    require(not os.path.lexists(destination), "restore_destination_exists")
    with tempfile.TemporaryDirectory(prefix="paper-bundle-restore-") as temp:
        data, manifest = unpack(bundle, expected_sha256, Path(temp))
        _, report = verify_staged(data, manifest, binary, runner=runner)
        destination.mkdir(mode=0o700)
        (destination / "accounts").mkdir(mode=0o700)
        # Install STOP markers before copying accounts. A partial candidate must
        # never look ready to run. REVIEW.json is written only after full audit.
        for marker in ("archive.sqlite.STOP", "accounts.forward.STOP"):
            archive.reserve_file(destination / marker)
        partitioned = manifest["version"] == 2
        for name, evidence in manifest["files"].items():
            (destination / name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            checked_copy(data / name, destination / name, MAX_FILE, evidence)
        template = supervisor.load_json(destination / "template.json")
        prepare_account_directories(destination, template, partitioned)
        restored = session_at(
            destination,
            binary,
            manifest["start_ms"],
            manifest["max_failures"],
            partitioned=partitioned,
        )
        audit_report(restored, report, archive_head=manifest["archive_head_sha256"], runner=runner)
        state = supervisor.new_state(restored)
        supervisor.publish(
            restored,
            state,
            "halted",
            "restored_review_required",
            clock,
            consecutive_failures=manifest["original_failures"],
            last_success_ms=manifest["last_success_ms"],
            last_report=report,
        )
        review = {
            "mode": "paper_restore_candidate",
            "live_orders_enabled": False,
            "bundle_sha256": expected_sha256,
            "session_sha256": manifest["session_sha256"],
            "report_sha256": manifest["files"]["report.json"]["sha256"],
            "archive_head_sha256": manifest["archive_head_sha256"],
            "operator_review_required": True,
        }
        write_json(destination / "REVIEW.json", review)
        fsync_tree_directories(destination)
        fsync_directory(destination.parent)
        return review


def report_digest(report):
    return hashlib.sha256(archive.canonical(report).encode("ascii")).hexdigest()


def invoke_partition_migration(source, destination, config, checkpoint, binary):
    """Fixed local migration command; no generic subcommand or environment."""
    with tempfile.TemporaryDirectory(prefix="paper-migrate-anchor-") as temporary:
        root = Path(temporary)
        anchor = root / "anchor.json"
        write_json(anchor, {"config": config, "checkpoint": checkpoint})
        output = root / "receipt.json"
        command = [
            str(binary),
            "paper-partition",
            "--mode",
            "migrate",
            "--input",
            str(anchor),
            "--database",
            str(source),
            "--directory",
            str(destination),
        ]
        try:
            with output.open("wb") as handle:
                process = subprocess.run(
                    command,
                    cwd=root,
                    env={},
                    stdout=handle,
                    stderr=subprocess.DEVNULL,
                    timeout=180,
                    check=False,
                )
        except subprocess.TimeoutExpired:
            raise supervisor.SupervisorError("partition_migration_timeout") from None
        require(process.returncode == 0, "partition_migration_refused")
        return supervisor.load_json(output)


def expected_partition_report(report):
    """Only backend limits may change; original economics and heads cannot."""
    return {
        **report,
        "max_event_count": supervisor.MAX_PARTITION_EVENTS,
        "max_bar_count": archive.MAX_PARTITION_FORWARD_BARS,
        "accounts": [
            {
                **item,
                "remaining_event_capacity": (
                    supervisor.MAX_PARTITION_EVENTS - item["checkpoint"]["head"]["sequence"]
                ),
            }
            for item in report["accounts"]
        ],
    }


def migration_destination(session, path):
    destination = Path(path)
    destination = destination.parent.resolve(strict=True) / destination.name
    require(not os.path.lexists(destination), "migration_destination_exists")
    require(
        not destination.is_relative_to(session.directory)
        and not session.directory.is_relative_to(destination)
        and destination
        not in (
            session.archive_path,
            session.binary,
            session.state_path,
            session.stop_path,
            session.lock_path,
        ),
        "migration_destination_overlaps_source",
    )
    return destination


def migrate_partitioned(
    session,
    destination,
    expected_report_sha256,
    *,
    runner=None,
    migrator=None,
    clock=archive.now_ms,
):
    """Create an audited, separately stopped partitioned session candidate.

    The source must already be stopped, independently pinned, and fully
    replayable. Preserve the source account and supervisor state. A public
    archive snapshot may include more bars than the last paper report, but
    only the exact reported historical prefix is migrated.
    """
    require(not supervisor.is_partitioned(session), "migration_requires_v1_source")
    require(
        isinstance(expected_report_sha256, str)
        and supervisor.DIGEST.fullmatch(expected_report_sha256),
        "invalid_expected_report_digest",
    )
    destination = migration_destination(session, destination)
    runner = runner or supervisor.invoke_paper_binary
    migrator = migrator or invoke_partition_migration
    with supervisor.owner(session):
        state = supervisor.read_state(session)
        require(
            state["status"] in ("stopped", "halted") and os.path.lexists(session.stop_path),
            "migration_source_must_be_stopped",
        )
        supervisor.regular(session.stop_path)
        report = state["last_report"]
        require(report is not None, "no_successful_paper_report")
        require(report_digest(report) == expected_report_sha256, "external_report_digest_mismatch")
        envelope, _ = historical_envelope(session, report)
        audit_report(session, report, runner=runner)
        sources = strategy_files(session.template)
        require(
            all(
                not os.path.lexists(session.directory / Path(root).name)
                for root in partition_roots(session.template)
            ),
            "mixed_source_storage",
        )
        for name in sources:
            supervisor.regular(session.directory / Path(name).name)

        # Create only after the source and independent digest have been checked.
        destination.mkdir(mode=0o700)
        (destination / "accounts").mkdir(mode=0o700)
        archive.reserve_file(destination / "accounts.forward.STOP")
        write_json(destination / "template.json", session.template)
        write_json(destination / "source-report.json", report)
        snapshot = archive.backup(session.archive_path, destination / "archive.sqlite")
        archive.reserve_file(destination / "archive.sqlite.STOP")
        target = session_at(
            destination,
            session.binary,
            session.start_ms,
            session.max_failures,
            partitioned=True,
        )
        with supervisor.owner(target):
            expected = expected_partition_report(report)
            for name, (root, checkpoint) in zip(
                sources, partition_checkpoints(session.template, report)
            ):
                receipt = migrator(
                    session.directory / Path(name).name,
                    destination / root,
                    session.template["account"],
                    checkpoint,
                    session.binary,
                )
                sequence = checkpoint["head"]["sequence"]
                sealed, tail = divmod(sequence, partition_files.SEGMENT_EVENTS)
                require(
                    receipt.get("mode") == "local_partitioned_paper_journal"
                    and receipt.get("live_orders_enabled") is False
                    and receipt.get("checkpoint") == checkpoint
                    and receipt.get("sealed_segments") == sealed
                    and receipt.get("active_tail_events") == tail
                    and receipt.get("max_events") == supervisor.MAX_PARTITION_EVENTS,
                    "partition_migration_receipt_mismatch",
                )
                partition_files.check_head(destination / root, checkpoint)

            # Independent read-only Rust replay from the original closed bars.
            # Verify the candidate's archive as well as its economic journal.
            migrated = runner(target, envelope, False, audit_only=True)
            supervisor.verify_report(envelope, migrated, report, partitioned=True)
            require(migrated == expected, "migration_changed_economic_report")
            audit_report(target, migrated, archive_head=snapshot["head_sha256"], runner=runner)
            # Before publishing a review receipt, ensure the original remains
            # stopped at exactly the retained report. Never modify source data.
            require(
                os.path.lexists(session.stop_path) and supervisor.read_state(session) == state,
                "migration_source_state_changed",
            )
            audit_report(session, report, runner=runner)
            write_json(destination / "report.json", migrated)
            supervisor.publish(
                target,
                supervisor.new_state(target),
                "halted",
                "migration_review_required",
                clock,
                consecutive_failures=state["consecutive_failures"],
                last_success_ms=state["last_success_ms"],
                last_report=migrated,
            )
            result = {
                "version": 1,
                "mode": "paper_partition_migration_candidate",
                "live_orders_enabled": False,
                "safe_to_submit": False,
                "operator_review_required": True,
                "source_report_sha256": expected_report_sha256,
                "report_sha256": report_digest(migrated),
                "session_sha256": migrated["session_sha256"],
                "archive_head_sha256": snapshot["head_sha256"],
                "report_archive_head_sha256": migrated["archive_head_sha256"],
                "accounts": migrated["accounts"],
            }
            fsync_tree_directories(destination)
            write_json(destination / "REVIEW.json", result)
            fsync_directory(destination)
            fsync_directory(destination.parent)
            return result


def review_resume(session, expected_report_sha256, *, runner=None, clock=archive.now_ms):
    """Clear only the local supervisor halt after explicit independently pinned review.

    Keep all economic risk latches, last successful report and trusted floors.
    This is not a process start, and does not remove either STOP marker.
    """
    require(
        isinstance(expected_report_sha256, str)
        and supervisor.DIGEST.fullmatch(expected_report_sha256),
        "invalid_expected_report_digest",
    )
    with supervisor.owner(session):
        state = supervisor.read_state(session)
        require(state["status"] in ("halted", "stopped"), "session_not_stopped")
        require(
            not os.path.lexists(session.stop_path)
            and not archive.stop_requested(session.archive_path),
            "operator_stop",
        )
        report = state["last_report"]
        require(report is not None, "no_successful_paper_report")
        actual = report_digest(report)
        require(actual == expected_report_sha256, "external_report_digest_mismatch")
        if state["reason"] == "migration_review_required":
            review = supervisor.load_json(
                supervisor.regular(session.directory.parent / "REVIEW.json")
            )
            require(
                review.get("mode") == "paper_partition_migration_candidate"
                and review.get("operator_review_required") is True
                and review.get("report_sha256") == actual
                and review.get("session_sha256") == report["session_sha256"]
                and review.get("accounts") == report["accounts"],
                "migration_review_receipt_mismatch",
            )
        audit_report(session, report, runner=runner)
        return supervisor.publish(
            session, state, "stopped", "operator_reviewed", clock, consecutive_failures=0
        )


def add_session_arguments(parser):
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--session-dir", type=Path, required=True)
    parser.add_argument("--start-open-ms", type=int, required=True)
    parser.add_argument("--max-failures", type=int, default=3)
    parser.add_argument("--partitioned", action="store_true")


def cli_session(args):
    return supervisor.make_session(
        args.archive,
        args.session_dir,
        args.binary,
        args.template,
        args.start_open_ms,
        args.max_failures,
        partitioned=args.partitioned,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    save = sub.add_parser("backup")
    add_session_arguments(save)
    save.add_argument("--destination", type=Path, required=True)
    daily = sub.add_parser("daily-backup")
    add_session_arguments(daily)
    daily.add_argument("--backup-dir", type=Path, required=True)
    daily.add_argument("--checkpoint-dir", type=Path, required=True)
    migrate = sub.add_parser("migrate-partitioned")
    add_session_arguments(migrate)
    migrate.add_argument("--destination", type=Path, required=True)
    migrate.add_argument("--expected-report-sha256", required=True)
    resume = sub.add_parser("review-resume")
    add_session_arguments(resume)
    resume.add_argument("--expected-report-sha256", required=True)
    for name in ("verify", "restore"):
        action = sub.add_parser(name)
        action.add_argument("--bundle", type=Path, required=True)
        action.add_argument("--expected-sha256", required=True)
        action.add_argument("--binary", type=Path, required=True)
        if name == "restore":
            action.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = capture(cli_session(args), args.destination)
        elif args.command == "daily-backup":
            session = cli_session(args)
            with supervisor.owner(session):
                result = daily_backup_locked(session, args.backup_dir, args.checkpoint_dir)
        elif args.command == "migrate-partitioned":
            result = migrate_partitioned(
                cli_session(args), args.destination, args.expected_report_sha256
            )
        elif args.command == "review-resume":
            state = review_resume(cli_session(args), args.expected_report_sha256)
            result = {
                "status": state["status"],
                "reason": state["reason"],
                "live_orders_enabled": False,
            }
        elif args.command == "verify":
            result = verify(args.bundle, args.expected_sha256, args.binary)
        else:
            result = restore(args.bundle, args.expected_sha256, args.binary, args.destination)
        print(archive.canonical(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except (
        supervisor.SupervisorError,
        archive.ArchiveError,
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        zipfile.BadZipFile,
        RuntimeError,
    ):
        parser.exit(2, "Paper recovery refused; preserve existing data and review the inputs.\n")


if __name__ == "__main__":
    raise SystemExit(main())
