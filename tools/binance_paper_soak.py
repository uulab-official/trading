"""Read-only, locally witnessed paper-pilot readiness and sampled uptime evidence.

No order execution, account mutation, credential access or new market requests.
The public collector and paper supervisor must be operated separately.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_ops as ops
from tools import binance_public_archive as archive

DURATION_MS = 14 * 86_400_000
MAX_GAP_MS = 360_000
DEEP_INTERVAL_MS = 3_000_000
MAX_DEEP_GAP_MS = 3_600_000
MAX_AGE_MS = 180_000
MAX_SAMPLES = 40_000
MAX_PAYLOAD = 16 * 1024
MAX_EVENTS_PER_BAR = 7
GOOD = ("reported_current", "risk_blocked")
DEEP = "independently_replayed_at_request"
HEAD_MATCH = "persisted_head_match_only"
BAD = (
    "unavailable",
    "waiting_for_report",
    "halted",
    "archive_not_current",
    "supervisor_not_current",
    "report_stale",
    "awaiting_paper_update",
    "capacity_reached",
    "audit_or_state_refused",
    "observer_refused",
    "history_regressed",
)


def require(condition, reason):
    if not condition:
        raise supervisor.SupervisorError(reason)


def integer(value, minimum=0, maximum=(1 << 63) - 1):
    require(type(value) is int and minimum <= value <= maximum, "invalid_integer")
    return value


def digest_text(value):
    require(isinstance(value, str) and supervisor.DIGEST.fullmatch(value), "invalid_digest")
    return value


def binary_digest(path):
    require(path.is_file(), "missing_paper_binary")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            size += len(block)
            require(size <= 128 * 1024 * 1024, "oversized_paper_binary")
            digest.update(block)
    require(size > 0, "empty_paper_binary")
    return digest.hexdigest()


def configuration(session):
    interval = session.template["timeframe"]
    require(interval in archive.INTERVALS, "invalid_pilot_interval")
    step = archive.INTERVALS[interval]
    start = integer(session.start_ms, 1)
    require(start % step == 0, "unaligned_pilot_start")
    strategies = [item["id"] for item in session.template["strategies"]]
    require(
        1 <= len(strategies) <= 8
        and all(isinstance(item, str) and ops.MAX_ID.fullmatch(item) for item in strategies)
        and len({item.lower() for item in strategies}) == len(strategies),
        "invalid_pilot_strategies",
    )
    cfg = {
        "version": 1,
        "session_identity_sha256": archive.digest("paper-soak-identity-v1", session.identity),
        "binary_sha256": binary_digest(session.binary),
        "interval": interval,
        "start_ms": start,
        "strategies": strategies,
        "duration_ms": DURATION_MS,
        "max_gap_ms": MAX_GAP_MS,
        "max_deep_gap_ms": MAX_DEEP_GAP_MS,
        "max_age_ms": MAX_AGE_MS,
    }
    if supervisor.is_partitioned(session):
        cfg["storage"] = "partitioned"
    return cfg


def capacity_plan(session, *, collector=ops.collect, clock=archive.now_ms):
    cfg = configuration(session)
    data = collector(session, clock=clock, max_age_ms=MAX_AGE_MS, deep_audit=False)
    reasons = []
    step = archive.INTERVALS[cfg["interval"]]
    future_bars = (DURATION_MS + step - 1) // step + 1
    count = data.get("input_bar_count")
    limit = data.get("max_bar_count")
    remaining = None
    if data.get("status") not in GOOD or data.get("live_orders_enabled") is not False:
        reasons.append("paper_observation_not_current")
    if (
        type(count) is not int
        or type(limit) is not int
        or not 2 <= count <= limit <= supervisor.bar_capacity(session)
    ):
        reasons.append("bar_capacity_unverified")
    elif count + future_bars > limit:
        reasons.append("insufficient_bar_capacity")
    rows = data.get("strategies") or []
    if [row.get("id") for row in rows] != cfg["strategies"]:
        reasons.append("account_capacity_unverified")
    else:
        capacities = []
        for row in rows:
            events = integer(row["events"], 1)
            cap = integer(row["event_limit"], events, supervisor.event_capacity(session))
            capacities.append(cap - events)
        remaining = min(capacities)
        if remaining < future_bars * MAX_EVENTS_PER_BAR:
            reasons.append("insufficient_conservative_event_capacity")
    return {
        "mode": "paper_pilot_capacity_plan",
        "live_orders_enabled": False,
        "eligible_for_sample_collection": not reasons,
        "interval": cfg["interval"],
        "planned_duration_ms": DURATION_MS,
        "additional_bars_budget": future_bars,
        "additional_event_budget_per_account": future_bars * MAX_EVENTS_PER_BAR,
        "existing_bar_count": count,
        "bar_limit": limit,
        "minimum_remaining_events": remaining,
        "reasons": reasons,
    }


def evidence_path(session, path):
    path = Path(path)
    path = path.parent.resolve(strict=True) / path.name
    require(
        not path.is_relative_to(session.directory)
        and path
        not in (
            session.archive_path,
            session.binary,
            session.state_path,
            session.lock_path,
            session.stop_path,
        ),
        "pilot_evidence_path_overlap",
    )
    return path


def create(session, path, *, collector=ops.collect, clock=archive.now_ms):
    path = evidence_path(session, path)
    plan = capacity_plan(session, collector=collector, clock=clock)
    require(plan["eligible_for_sample_collection"], "paper_pilot_capacity_or_status_refused")
    cfg = configuration(session)
    path = archive.new_archive_path(path)
    archive.reserve_file(path)
    with archive.connection(path) as db, db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE soak_meta (id INTEGER PRIMARY KEY CHECK(id=1), "
            "config TEXT NOT NULL, count INTEGER NOT NULL, head TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE soak_samples (seq INTEGER PRIMARY KEY, "
            "payload TEXT NOT NULL, hash TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO soak_meta VALUES (1, ?, 0, ?)",
            (archive.canonical(cfg), archive.digest("paper-soak-genesis-v1", cfg)),
        )
    return plan


def valid_sample(cfg, sample):
    fields = {"started_ms", "finished_ms", "status", "verification", "deep_requested", "evidence"}
    require(isinstance(sample, dict) and set(sample) == fields, "invalid_sample_shape")
    start = integer(sample["started_ms"], 1)
    end = integer(sample["finished_ms"], start, start + MAX_GAP_MS)
    require(type(sample["deep_requested"]) is bool, "invalid_deep_flag")
    status = sample["status"]
    if status in BAD:
        require(
            sample["verification"] == "not_verified" and sample["evidence"] is None,
            "invalid_failure_sample",
        )
        return sample
    require(status in GOOD, "invalid_sample_status")
    require(sample["verification"] in (HEAD_MATCH, DEEP), "unverified_sample")
    require(
        not sample["deep_requested"] or sample["verification"] == DEEP,
        "missing_requested_deep_audit",
    )
    evidence = sample["evidence"]
    require(
        isinstance(evidence, dict)
        and set(evidence)
        == {
            "session_sha256",
            "archive_head",
            "bar_count",
            "last_open_ms",
            "archive_success_ms",
            "paper_success_ms",
            "accounts",
        },
        "invalid_sample_evidence",
    )
    digest_text(evidence["session_sha256"])
    digest_text(evidence["archive_head"])
    step = archive.INTERVALS[cfg["interval"]]
    bar_limit = (
        archive.MAX_PARTITION_FORWARD_BARS
        if cfg.get("storage") == "partitioned"
        else archive.MAX_FORWARD_BARS
    )
    count = integer(evidence["bar_count"], 2, bar_limit)
    last = integer(evidence["last_open_ms"], 1)
    require(last == cfg["start_ms"] + (count - 1) * step, "sample_range_mismatch")
    # Evaluate the close boundary at the time of collection, not at report time.
    target = (start - archive.CLOSE_GRACE_MS) // step * step - step
    latest_possible = (end + archive.MAX_CLOCK_SKEW_MS) // step * step - step
    require(target <= last <= latest_possible, "sample_candle_not_current")
    for key in ("archive_success_ms", "paper_success_ms"):
        integer(evidence[key], max(1, start - MAX_AGE_MS), end)
    accounts = evidence["accounts"]
    require(
        isinstance(accounts, list) and [row["id"] for row in accounts] == cfg["strategies"],
        "sample_account_identity",
    )
    for row in accounts:
        require(set(row) == {"id", "sequence", "hash"}, "invalid_sample_account")
        event_limit = (
            supervisor.MAX_PARTITION_EVENTS
            if cfg.get("storage") == "partitioned"
            else supervisor.MAX_EVENT_COUNT
        )
        integer(row["sequence"], count, event_limit)
        digest_text(row["hash"])
    return sample


def follows(previous, current):
    """Reject regressing/forked heads; full prefix checks belong to the auditor."""
    if previous is None:
        return True
    older = previous["evidence"]
    newer = current["evidence"]
    bars = newer["bar_count"] - older["bar_count"]
    if newer["session_sha256"] != older["session_sha256"] or bars < 0:
        return False
    if (bars == 0) != (older["archive_head"] == newer["archive_head"]):
        return False
    for left, right in zip(older["accounts"], newer["accounts"]):
        if bars == 0 and left != right:
            return False
        if right["sequence"] - left["sequence"] < bars or (
            right["sequence"] == left["sequence"]
        ) != (right["hash"] == left["hash"]):
            return False
    return True


class Coverage:
    def __init__(self):
        self.count = 0
        self.failures = 0
        self.risk_blocks = 0
        self.deep_count = 0
        self.gaps = 0
        self.last = None
        self.last_good = None
        self.last_deep_ms = None
        self.streak_start_ms = None
        self.first_qualifying_window = None

    def deep_due(self, now):
        return (
            self.last_deep_ms is None
            or now - self.last_deep_ms >= DEEP_INTERVAL_MS
            or self.last is None
            or now - self.last["started_ms"] > MAX_GAP_MS
        )

    def add(self, sample):
        start = sample["started_ms"]
        if self.last is not None:
            require(
                start > self.last["started_ms"] and start >= self.last["finished_ms"],
                "regressing_or_overlapping_sample_time",
            )
            if start - self.last["started_ms"] > MAX_GAP_MS:
                self.gaps += 1
                self.streak_start_ms = None
                self.last_deep_ms = None
        if sample["status"] in GOOD:
            require(follows(self.last_good, sample), "sample_history_regressed")
            if self.last_deep_ms is not None and start - self.last_deep_ms > MAX_DEEP_GAP_MS:
                self.streak_start_ms = None
                self.last_deep_ms = None
            if sample["verification"] == DEEP:
                self.deep_count += 1
                self.last_deep_ms = start
                if self.streak_start_ms is None:
                    self.streak_start_ms = start
            if sample["status"] == "risk_blocked":
                self.risk_blocks += 1
            self.last_good = sample
        else:
            self.failures += 1
            self.streak_start_ms = None
            self.last_deep_ms = None
        self.count += 1
        self.last = sample
        if (
            self.first_qualifying_window is None
            and self.streak_start_ms is not None
            and self.last_deep_ms is not None
            and start - self.streak_start_ms >= DURATION_MS
            and 0 <= sample["finished_ms"] - self.last_deep_ms <= MAX_DEEP_GAP_MS
        ):
            self.first_qualifying_window = {
                "started_ms": self.streak_start_ms,
                "last_sample_started_ms": start,
                "qualified_ms": sample["finished_ms"],
                "last_deep_started_ms": self.last_deep_ms,
                "elapsed_ms": start - self.streak_start_ms,
                "qualifying_sample_number": self.count,
            }

    def report(self, now):
        integer(now, 1)
        last = self.last
        span = 0
        current = False
        if last is not None:
            current = 0 <= now - last["finished_ms"] <= MAX_GAP_MS
            if self.streak_start_ms is not None:
                span = last["started_ms"] - self.streak_start_ms
        deep_current = (
            self.last_deep_ms is not None and 0 <= now - self.last_deep_ms <= MAX_DEEP_GAP_MS
        )
        # Historical acceptance is reproducible from the audited journal even
        # after the foreground pilot exits. Do not confuse it with a current
        # health check, or accept a journal whose latest timestamp is future.
        historical = (
            self.first_qualifying_window
            if last is not None and now >= last["finished_ms"]
            else None
        )
        return {
            "mode": "paper_pilot_sampled_evidence",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "actual_exchange_authentication_verified": False,
            "continuous_uptime_proven": False,
            "sampled_window_complete": current and deep_current and span >= DURATION_MS,
            "historical_sampled_window_complete": historical is not None,
            "first_qualifying_window": None if historical is None else dict(historical),
            "healthy_streak_ms": span,
            "required_duration_ms": DURATION_MS,
            "samples": self.count,
            "unhealthy_samples": self.failures,
            "risk_blocked_samples": self.risk_blocks,
            "deep_audits": self.deep_count,
            "sampling_gaps": self.gaps,
            "last_status": None if last is None else last["status"],
            "last_sample_ms": None if last is None else last["finished_ms"],
            "last_deep_ms": self.last_deep_ms,
            "evidence_current": current,
        }


def audit(db, cfg, *, expected_heads=None):
    rows = db.execute("SELECT * FROM soak_meta LIMIT 2").fetchall()
    require(len(rows) == 1 and rows[0]["id"] == 1, "invalid_soak_metadata")
    meta = rows[0]
    require(meta["config"] == archive.canonical(cfg), "soak_configuration_changed")
    integer(meta["count"], 0, MAX_SAMPLES)
    head = archive.digest("paper-soak-genesis-v1", cfg)
    if expected_heads is not None:
        require(len(expected_heads) == meta["count"] + 1, "external_soak_count_mismatch")
        require(digest_text(expected_heads[0]) == head, "external_soak_receipt_mismatch")
    coverage = Coverage()
    for row in db.execute(
        "SELECT seq, CASE WHEN length(CAST(payload AS BLOB)) <= ? THEN payload END AS payload, "
        "hash FROM soak_samples ORDER BY seq LIMIT ?",
        (MAX_PAYLOAD, MAX_SAMPLES + 1),
    ):
        seq = coverage.count + 1
        require(seq <= meta["count"] and row["seq"] == seq, "soak_sequence_gap")
        require(isinstance(row["payload"], str), "oversized_soak_sample")
        sample = valid_sample(
            cfg, json.loads(row["payload"], object_pairs_hook=archive.unique_object)
        )
        require(archive.canonical(sample) == row["payload"], "noncanonical_soak_sample")
        head = archive.digest("paper-soak-sample-v1", seq, head, sample)
        require(head == row["hash"], "soak_sample_hash_mismatch")
        if expected_heads is not None:
            require(digest_text(expected_heads[seq]) == head, "external_soak_receipt_mismatch")
        coverage.add(sample)
    require(coverage.count == meta["count"] and head == meta["head"], "soak_head_mismatch")
    return coverage, head


def failure_sample(start, end, requested, status):
    return {
        "started_ms": start,
        "finished_ms": end,
        "status": status,
        "verification": "not_verified",
        "deep_requested": requested,
        "evidence": None,
    }


def normalize(cfg, data, start, end, deep):
    require(data.get("live_orders_enabled") is False, "invalid_execution_flag")
    status = data["status"]
    if status not in GOOD:
        return failure_sample(start, end, deep, status if status in BAD else "observer_refused")
    capture = data["archive"]
    state = data["supervisor"]
    require(
        capture["capture_current"] is True
        and capture["head_sha256"] == data["report_archive_head"]
        and capture["interval"] == cfg["interval"]
        and state["status"] == "paper_current",
        "invalid_current_observation",
    )
    sample = {
        "started_ms": start,
        "finished_ms": end,
        "status": status,
        "verification": data["verification"],
        "deep_requested": deep,
        "evidence": {
            "session_sha256": data["session_sha256"],
            "archive_head": capture["head_sha256"],
            "bar_count": data["input_bar_count"],
            "last_open_ms": capture["last_open_ms"],
            "archive_success_ms": capture["last_success_ms"],
            "paper_success_ms": state["last_success_ms"],
            "accounts": [
                {"id": row["id"], "sequence": row["events"], "hash": row["checkpoint_sha256"]}
                for row in data["strategies"]
            ],
        },
    }
    return valid_sample(cfg, sample)


def sample(session, path, *, collector=ops.collect, clock=archive.now_ms, expected_head=None):
    cfg = configuration(session)
    path = evidence_path(session, path)
    with archive.connection(path) as db, db:
        db.execute("BEGIN IMMEDIATE")
        coverage, head = audit(db, cfg)
        if expected_head is not None:
            require(digest_text(expected_head) == head, "external_soak_head_mismatch")
        require(coverage.count < MAX_SAMPLES, "soak_sample_capacity")
        start = integer(clock(), 1)
        if coverage.last is not None:
            require(start > coverage.last["started_ms"], "regressing_sample_time")
        deep = coverage.deep_due(start)
        try:
            data = collector(session, clock=clock, max_age_ms=MAX_AGE_MS, deep_audit=deep)
            end = clock()
            observed = normalize(cfg, data, start, end, deep)
            if observed["status"] in GOOD and not follows(coverage.last_good, observed):
                observed = failure_sample(start, end, deep, "history_regressed")
        except (
            ValueError,
            OSError,
            sqlite3.Error,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
        ):
            observed = failure_sample(start, clock(), deep, "observer_refused")
        require(configuration(session) == cfg, "soak_binary_or_configuration_changed")
        valid_sample(cfg, observed)
        coverage.add(observed)
        payload = archive.canonical(observed)
        require(len(payload.encode("ascii")) <= MAX_PAYLOAD, "oversized_soak_sample")
        new_head = archive.digest("paper-soak-sample-v1", coverage.count, head, observed)
        db.execute("INSERT INTO soak_samples VALUES (?, ?, ?)", (coverage.count, payload, new_head))
        db.execute("UPDATE soak_meta SET count=?, head=? WHERE id=1", (coverage.count, new_head))
        return {
            **coverage.report(clock()),
            "head_sha256": new_head,
            "independent_head_verified": False,
        }


def report(session, path, *, expected_head=None, expected_heads=None, clock=archive.now_ms):
    cfg = configuration(session)
    with archive.connection(evidence_path(session, path), readonly=True) as db:
        db.execute("BEGIN")
        coverage, head = audit(db, cfg, expected_heads=expected_heads)
        if expected_head is not None:
            require(digest_text(expected_head) == head, "external_soak_head_mismatch")
        return {
            **coverage.report(clock()),
            "head_sha256": head,
            "independent_head_verified": expected_head is not None or expected_heads is not None,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "init", "sample", "report"))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--session-dir", type=Path, required=True)
    parser.add_argument("--start-open-ms", type=int, required=True)
    parser.add_argument("--max-failures", type=int, default=3)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--partitioned", action="store_true")
    parser.add_argument("--expected-head")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=300)
    args = parser.parse_args(argv)
    try:
        require(60 <= args.poll_seconds <= 300, "invalid_soak_poll_interval")
        require(not args.loop or args.command == "sample", "loop_requires_sample")
        require(args.expected_head is None or args.command == "report", "head_requires_report")
        session = supervisor.make_session(
            args.archive,
            args.session_dir,
            args.binary,
            args.template,
            args.start_open_ms,
            args.max_failures,
            partitioned=args.partitioned,
        )
        if args.command == "plan":
            data = capacity_plan(session)
            print(archive.canonical(data))
            return 0 if data["eligible_for_sample_collection"] else 2
        require(args.evidence is not None, "evidence_path_required")
        if args.command == "init":
            print(archive.canonical(create(session, args.evidence)))
            return 0
        if args.command == "report":
            data = report(session, args.evidence, expected_head=args.expected_head)
            print(archive.canonical(data))
            return 0 if data["sampled_window_complete"] else 2
        while True:
            started = time.monotonic()
            data = sample(session, args.evidence)
            print(archive.canonical(data), flush=True)
            if not args.loop:
                return 0 if data["last_status"] in GOOD else 2
            time.sleep(max(0, args.poll_seconds - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError, IndexError):
        parser.exit(2, "Paper pilot evidence refused; preserve evidence and inspect locally.\n")


if __name__ == "__main__":
    raise SystemExit(main())
