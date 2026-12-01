"""Read-only partition catalog inspection for dashboard and snapshot copying.

This checks bounded metadata and committed file presence, NOT economic replay.
The Rust verifier independently authenticates the entire expected journal.
"""

import json
import re
import stat
from pathlib import Path

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_public_archive as archive

SEGMENT_EVENTS = 1024
MAX_SEGMENTS = supervisor.MAX_PARTITION_EVENTS // SEGMENT_EVENTS
MAX_SEGMENT_BYTES = SEGMENT_EVENTS * 4097 + 2
SEGMENT_NAME = re.compile(r"segment-[0-9]{12}-[0-9a-f]{64}\.json\Z")


def require(condition, reason):
    supervisor.require(condition, reason)


def committed_members(directory, expected):
    """Inspect the catalog snapshot, including exact global ranges and tail head."""
    directory = Path(directory)
    segments = directory / "segments"
    require(directory.is_dir() and not directory.is_symlink(), "invalid_partition_directory")
    require(segments.is_dir() and not segments.is_symlink(), "invalid_segment_directory")
    sequence = expected["head"]["sequence"]
    require(
        type(sequence) is int and 0 <= sequence <= supervisor.MAX_PARTITION_EVENTS,
        "invalid_partition_sequence",
    )
    require(supervisor.DIGEST.fullmatch(expected["head"]["hash"]), "invalid_partition_hash")
    with archive.connection(directory / "catalog.sqlite", readonly=True) as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT id,version,ledger_id,head_seq,head_hash FROM partition_meta LIMIT 2"
        ).fetchall()
        require(len(rows) == 1, "invalid_partition_metadata")
        row = rows[0]
        require(
            row["id"] == 1
            and row["version"] == 1
            and row["ledger_id"] == expected["ledger_id"]
            and row["head_seq"] == sequence
            and row["head_hash"] == expected["head"]["hash"],
            "account_head_mismatch",
        )
        count, tail_count = divmod(sequence, SEGMENT_EVENTS)
        descriptors = db.execute(
            "SELECT first_seq, CASE WHEN length(CAST(descriptor AS BLOB))<=4096 "
            "THEN descriptor END AS descriptor FROM partition_segments ORDER BY first_seq LIMIT ?",
            (MAX_SEGMENTS + 1,),
        ).fetchall()
        require(len(descriptors) == count, "partition_segment_count_mismatch")
        members = {}
        previous = None
        for index, record in enumerate(descriptors):
            descriptor = json.loads(record["descriptor"], object_pairs_hook=archive.unique_object)
            first = index * SEGMENT_EVENTS + 1
            require(
                isinstance(descriptor, dict)
                and set(descriptor)
                == {
                    "first_sequence",
                    "last_sequence",
                    "previous_hash",
                    "last_hash",
                    "bytes",
                    "sha256",
                }
                and record["first_seq"] == descriptor["first_sequence"] == first
                and descriptor["last_sequence"] == first + SEGMENT_EVENTS - 1
                and all(
                    isinstance(descriptor[key], str)
                    and supervisor.DIGEST.fullmatch(descriptor[key])
                    for key in ("previous_hash", "last_hash", "sha256")
                )
                and (previous is None or previous == descriptor["previous_hash"])
                and type(descriptor["bytes"]) is int
                and 0 < descriptor["bytes"] <= MAX_SEGMENT_BYTES,
                "invalid_partition_descriptor",
            )
            name = f"segment-{first:012d}-{descriptor['sha256']}.json"
            members[name] = {"size": descriptor["bytes"], "sha256": descriptor["sha256"]}
            previous = descriptor["last_hash"]
        tail = db.execute(
            "SELECT seq,prev_hash,event_hash FROM partition_tail ORDER BY seq LIMIT ?",
            (SEGMENT_EVENTS,),
        ).fetchall()
        require(len(tail) == tail_count, "partition_tail_count_mismatch")
        for index, row in enumerate(tail):
            require(
                row["seq"] == count * SEGMENT_EVENTS + index + 1
                and (previous is None or row["prev_hash"] == previous)
                and isinstance(row["event_hash"], str)
                and supervisor.DIGEST.fullmatch(row["event_hash"]),
                "partition_tail_head_mismatch",
            )
            previous = row["event_hash"]
        require(
            sequence == 0 or previous == expected["head"]["hash"], "partition_tail_head_mismatch"
        )
    return members


def check_head(directory, expected):
    members = committed_members(directory, expected)
    for name, evidence in members.items():
        info = (Path(directory) / "segments" / name).lstat()
        require(
            stat.S_ISREG(info.st_mode) and info.st_size == evidence["size"],
            "partition_segment_file_missing_or_changed",
        )
    return members
