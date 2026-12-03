"""Measure PAPER evidence verification at synthetic 14-day sample volume.

Only disposable fixture data. No market requests, Rust execution, actual
account data, or real elapsed-uptime evidence is created or retained.
"""

import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_paper_evidence_archive as retained
from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_public_archive as archive

STEP_MS = 60_000
POLL_MS = 300_000
START_MS = 28_000_000 * STEP_MS
WARMUP_BARS = 48
SAMPLES = soak.DURATION_MS // POLL_MS + 1
STRATEGIES = [f"synthetic-{index}" for index in range(1, 9)]


def require(condition, reason):
    supervisor.require(condition, reason)


class Fixture:
    """Synthetic clock and observation hashes, never a financial replay."""

    def __init__(self, session):
        self.session = session
        self.now = START_MS + WARMUP_BARS * STEP_MS + archive.CLOSE_GRACE_MS

    def clock(self):
        return self.now

    def collect(self, session, *, clock, max_age_ms, deep_audit):
        require(session == self.session, "fixture_session_mismatch")
        now = clock()
        bars = (now - START_MS - archive.CLOSE_GRACE_MS) // STEP_MS
        head = archive.digest("synthetic-market-fixture", bars)
        return {
            "live_orders_enabled": False,
            "status": "reported_current",
            "verification": soak.DEEP if deep_audit else soak.HEAD_MATCH,
            "input_bar_count": bars,
            "max_bar_count": supervisor.bar_capacity(session),
            "archive": {
                "capture_current": True,
                "head_sha256": head,
                "interval": "1m",
                "last_open_ms": START_MS + (bars - 1) * STEP_MS,
                "last_success_ms": now,
            },
            "supervisor": {"status": "paper_current", "last_success_ms": now},
            "report_archive_head": head,
            "session_sha256": archive.digest("synthetic-scale-fixture"),
            "strategies": [
                {
                    "id": name,
                    "events": 3 * bars,
                    "event_limit": supervisor.event_capacity(session),
                    "checkpoint_sha256": archive.digest("synthetic-account-fixture", name, bars),
                }
                for name in STRATEGIES
            ],
        }


def seed_fixture(session, evidence, anchors, fixture, count):
    """Bulk seed a valid fixture history; not a measurement of collection cycles."""
    soak.create(session, evidence, collector=fixture.collect, clock=fixture.clock)
    anchors.mkdir(mode=0o700)
    cfg = soak.configuration(session)
    coverage = soak.Coverage()
    head = archive.digest("paper-soak-genesis-v1", cfg)
    heads = [head]
    with archive.connection(evidence) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for seq in range(1, count + 1):
            now = fixture.clock()
            deep = coverage.deep_due(now)
            data = fixture.collect(
                session, clock=fixture.clock, max_age_ms=soak.MAX_AGE_MS, deep_audit=deep
            )
            sample = soak.normalize(cfg, data, now, now, deep)
            coverage.add(sample)
            head = archive.digest("paper-soak-sample-v1", seq, head, sample)
            db.execute(
                "INSERT INTO soak_samples VALUES (?, ?, ?)",
                (seq, archive.canonical(sample), head),
            )
            heads.append(head)
            fixture.now += POLL_MS
        db.execute("UPDATE soak_meta SET count=?, head=? WHERE id=1", (count, head))
    # Original retained receipt bytes use the normal schema and writer.
    # This is a fixture generator, not a substitute for per-sample publication.
    for seq, digest in enumerate(heads):
        record = pilot.anchor_record(session, {"samples": seq, "head_sha256": digest})
        recovery.write_json(pilot.anchor_path(anchors, seq), record)
    recovery.fsync_directory(anchors)
    return head


def run(*, samples=SAMPLES):
    require(type(samples) is int and 2 <= samples <= SAMPLES, "invalid_fixture_size")
    elapsed = {}

    def measure(name, action):
        started = time.monotonic_ns()
        value = action()
        elapsed[name] = round((time.monotonic_ns() - started) / 1_000_000, 3)
        return value

    # The CLI exposes no source/destination parameters. Nothing from this
    # disposable synthetic session may be imported into a real paper pilot.
    with tempfile.TemporaryDirectory(prefix="synthetic-paper-scale-") as directory:
        root = Path(directory).resolve()
        market = root / "archive.sqlite"
        archive.create(market, "DEMOUSDT", "1m", START_MS)
        accounts = root / "accounts"
        accounts.mkdir(mode=0o700)
        binary = root / "synthetic-binary-identity"
        binary.write_bytes(b"Not a Rust executable; synthetic evidence benchmark only")
        session = supervisor.Session(
            archive_path=market,
            directory=accounts,
            binary=binary,
            template={
                "timeframe": "1m",
                "strategies": [{"id": name} for name in STRATEGIES],
            },
            start_ms=START_MS,
            max_failures=1,
            partitioned=True,
        )
        evidence = root / "pilot.sqlite"
        checkpoints = root / "checkpoints"
        checkpoints.mkdir(mode=0o700)
        anchors = pilot.anchor_directory(session, checkpoints)
        fixture = Fixture(session)
        previous = measure(
            "fixture_seed_ms",
            lambda: seed_fixture(session, evidence, anchors, fixture, samples - 1),
        )
        report = measure(
            "full_receipt_replay_ms",
            lambda: pilot.latest_anchor(session, evidence, anchors, clock=fixture.clock),
        )
        require(
            report["head_sha256"] == previous
            and report["samples"] == samples - 1
            and report["independent_head_verified"] is True,
            "fixture_replay_mismatch",
        )

        def append():
            result = soak.sample(
                session,
                evidence,
                collector=fixture.collect,
                clock=fixture.clock,
                expected_head=previous,
            )
            recovery.publish_json_exclusive(
                pilot.anchor_path(anchors, result["samples"]),
                pilot.anchor_record(session, result),
            )
            return result

        current = measure("audit_append_and_receipt_ms", append)
        head = current["head_sha256"]
        complete = samples == SAMPLES
        require(
            current["samples"] == samples
            and current["unhealthy_samples"] == 0
            and current["historical_sampled_window_complete"] is complete,
            "fixture_append_mismatch",
        )
        target = root / "historical-evidence"
        manifest = measure(
            "portable_capture_ms",
            lambda: retained.capture(
                session, evidence, checkpoints, target, head, clock=fixture.clock
            ),
        )
        verified = measure(
            "portable_verify_ms",
            lambda: retained.verify(target, manifest, head, clock=fixture.clock),
        )
        require(
            verified["head_sha256"] == head
            and verified["samples"] == samples
            and verified["receipt_sequence_verified"] is True
            and verified["historical_sampled_window_complete"] is complete,
            "fixture_archive_mismatch",
        )
        database_bytes = (target / "evidence.sqlite").stat().st_size
        receipt_bytes = sum(path.stat().st_size for path in (target / "receipts").iterdir())
        receipt = target / "receipts" / "sample-000001.json"
        receipt.write_bytes(receipt.read_bytes() + b" ")
        try:
            retained.verify(target, manifest, head, clock=fixture.clock)
        except supervisor.SupervisorError as error:
            require(str(error) == "archived_receipt_digest_mismatch", "unexpected_tamper_failure")
        else:
            raise supervisor.SupervisorError("tampered_fixture_receipt_accepted")
        return {
            "version": 1,
            "mode": "synthetic_paper_evidence_scale_lab",
            "samples": samples,
            "strategy_count": len(STRATEGIES),
            "fixture_bar_count": WARMUP_BARS + (samples - 1) * (POLL_MS // STEP_MS),
            "synthetic_clock_span_ms": (samples - 1) * POLL_MS,
            "synthetic_window_replayed": complete,
            "standalone_database_bytes": database_bytes,
            "retained_receipt_bytes": receipt_bytes,
            "timings_ms": elapsed,
            "tamper_refused": True,
            "actual_elapsed_pilot_verified": False,
            "actual_rust_economic_replay_performed": False,
            "market_request_performed": False,
            "full_pilot_storage_capacity_proven": False,
            "profitability_proven": False,
            "live_orders_enabled": False,
            "safe_to_submit": False,
        }


def main():
    with (
        patch("socket.socket.connect", side_effect=AssertionError("network forbidden")),
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.getaddrinfo", side_effect=AssertionError("DNS forbidden")),
    ):
        try:
            print(archive.canonical(run()))
            return 0
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError):
            print("Synthetic evidence scale lab refused.", file=sys.stderr)
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
