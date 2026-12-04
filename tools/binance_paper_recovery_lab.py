"""Synthetic two-week clock-driven paper recovery drill with the actual Rust binary.

Run only in a dedicated temporary directory. No network or broker operations.
"""

import argparse
import json
import multiprocessing
import os
import tempfile
import time
from pathlib import Path

from tools import binance_paper_evidence_archive as retained
from tools import binance_paper_forward_supervisor as supervisor
from tools import binance_paper_ops as ops
from tools import binance_paper_pilot as pilot
from tools import binance_paper_recovery as recovery
from tools import binance_paper_soak as soak
from tools import binance_paper_workspace as workspace
from tools import binance_paper_workspace_verify as workspace_verify
from tools import binance_public_archive as archive

ROOT = Path(__file__).resolve().parents[1]
STEP = 3_600_000
START = STEP * 500_000
BARS = 14 * 24 + 3


class SyntheticFeed:
    def __init__(self, scenario):
        self.bars = scenario["bars"]
        self.count = 3

    def clock(self):
        return START + self.count * STEP + archive.CLOSE_GRACE_MS

    def fetch(self, route, params):
        if route == "time":
            return {"serverTime": self.clock()}
        assert route == "klines"
        assert params["symbol"] == "DEMOUSDT" and params["interval"] == "1h"
        first = (params["startTime"] - START) // STEP
        result = []
        for index in range(first, first + params["limit"]):
            assert 0 <= index < self.count
            bar = self.bars[index]
            stamp = bar["open_ms"]
            result.append(
                [
                    stamp,
                    bar["open"],
                    bar["high"],
                    bar["low"],
                    bar["close"],
                    bar["volume"],
                    stamp + STEP - 1,
                    "0",
                    1,
                    "0",
                    "0",
                    "0",
                ]
            )
        return result


def crash_after_sample_commit(session, evidence, prior_head, clock):
    """A disposable child commits SQLite evidence, then exits without a receipt."""
    with archive.owner(session.archive_path), supervisor.owner(session):
        result = soak.sample(session, evidence, clock=clock, expected_head=prior_head)
        if result["last_status"] not in soak.GOOD:
            raise AssertionError("fixture observation not healthy")
        # The SQLite transaction has committed. Bypass Python cleanup just as a
        # process failure between evidence commit and receipt publication would.
        os._exit(77)


def verify_interrupted_pilot(session, evidence, backups, checkpoints, feed, prior):
    """Real subprocess crash and restart with the actual Rust-backed paper state."""
    anchors = pilot.anchor_directory(session, checkpoints)
    original = supervisor.read_state(session)
    head = prior["head_sha256"]
    count = prior["samples"]
    saved_receipt = pilot.anchor_path(anchors, count).read_bytes()
    archive_before = archive.status(session.archive_path, clock=feed.clock)
    observed_ms = feed.clock() + 1000

    def clock():
        return observed_ms

    process = multiprocessing.get_context("fork").Process(
        target=crash_after_sample_commit,
        args=(session, evidence, head, clock),
    )
    process.start()
    try:
        process.join(60)
        assert not process.is_alive(), "interrupted paper fixture timed out"
        assert process.exitcode == 77, process.exitcode
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()

    unanchored = soak.report(session, evidence, clock=clock)
    assert unanchored["samples"] == count + 1
    assert unanchored["head_sha256"] != head
    assert not pilot.anchor_path(anchors, count + 1).exists()
    assert supervisor.read_state(session) == original
    try:
        pilot.preflight(session, evidence, backups, checkpoints, clock=clock)
    except supervisor.SupervisorError:
        assert supervisor.read_state(session) == original
    else:
        raise AssertionError("Preflight accepted an interrupted evidence pair")

    def forbidden_fetch(*_args):
        raise AssertionError("Restart contacted the market before reconciling evidence")

    try:
        pilot.run(session, evidence, backups, checkpoints, clock=clock, fetch=forbidden_fetch)
    except supervisor.SupervisorError:
        pass
    else:
        raise AssertionError("Restart accepted an interrupted evidence pair")

    halted = supervisor.read_state(session)
    assert halted["status"] == "halted"
    assert halted["reason"] == "pilot_startup_integrity_refused"
    assert halted["last_report"] == original["last_report"]
    assert halted["last_success_ms"] == original["last_success_ms"]
    assert halted["consecutive_failures"] == original["consecutive_failures"]
    assert archive.status(session.archive_path, clock=feed.clock) == archive_before
    assert soak.report(session, evidence, clock=clock) == unanchored
    assert pilot.anchor_path(anchors, count).read_bytes() == saved_receipt
    assert not pilot.anchor_path(anchors, count + 1).exists()
    assert ops.collect(session, clock=clock)["status"] not in soak.GOOD
    return True


def run(binary, *, partitioned=False):
    started = time.monotonic()
    fixture = ROOT / "apps/server/config/paper_forward_example.json"
    scenario = json.loads(fixture.read_text(encoding="utf-8"))["scenario"]
    scenario["timeframe"] = "1h"
    originals = scenario["bars"]
    bars = []
    for index in range(BARS + 1):
        item = originals[index % len(originals)]
        bars.append({**item, "open_ms": START + index * STEP})
    scenario["bars"] = bars
    feed = SyntheticFeed(scenario)
    with tempfile.TemporaryDirectory(prefix="paper-recovery-lab-") as temp:
        root = Path(temp)
        path = root / "archive.sqlite"
        template = root / "template.json"
        accounts = root / "accounts"
        accounts.mkdir()
        recovery.write_json(template, {**scenario, "bars": []})
        archive.create(path, "DEMOUSDT", "1h", START)
        session = supervisor.make_session(
            path, accounts, binary, template, START, 3, partitioned=partitioned
        )
        previous = None
        with (
            supervisor.owner(session) as lock_fd,
            supervisor.IncrementalRunner(session, lock_fd) as runner,
        ):
            for count in (3, 100, 200, BARS):
                feed.count = count
                assert archive.sync_once(path, fetch=feed.fetch, clock=feed.clock) == "caught_up"
                state = supervisor.cycle(
                    session, initialize=previous is None, runner=runner, clock=feed.clock
                )
                assert state["status"] == "paper_current", state["reason"]
                report = state["last_report"]
                assert report["input_bar_count"] == count
                if previous is not None:
                    assert report["session_sha256"] == previous["session_sha256"]
                    for old, new in zip(previous["accounts"], report["accounts"]):
                        assert (
                            old["checkpoint"]["head"]["sequence"]
                            < new["checkpoint"]["head"]["sequence"]
                        )
                previous = report
                if count == 100:
                    audit = ops.collect(session, clock=feed.clock, deep_audit=True)
                    assert audit["verification"] == "independently_replayed_at_request", audit[
                        "status"
                    ]

        audit = ops.collect(session, clock=feed.clock, deep_audit=True)
        assert audit["verification"] == "independently_replayed_at_request", audit["status"]
        assert audit["live_orders_enabled"] is False
        bundle = root / "backup.zip"
        receipt = recovery.capture(session, bundle)
        digest = receipt["bundle_sha256"]
        assert recovery.verify(bundle, digest, binary)["report_sha256"] == receipt["report_sha256"]
        restored_dir = root / "restored"
        result = recovery.restore(bundle, digest, binary, restored_dir, clock=feed.clock)
        assert result["operator_review_required"]
        restored = recovery.session_at(restored_dir, binary, START, 3, partitioned=partitioned)
        state = supervisor.read_state(restored)
        assert state["status"] == "halted" and state["last_report"] == previous
        assert restored.stop_path.is_file() and archive.stop_requested(restored.archive_path)
        with supervisor.owner(restored):
            assert supervisor.cycle(restored, clock=feed.clock) == state
        # Explicitly reviewed paper-only resume preserves economic history.
        restored.stop_path.unlink()
        Path(f"{restored.archive_path}.STOP").unlink()
        reviewed = recovery.review_resume(restored, receipt["report_sha256"], clock=feed.clock)
        assert reviewed["status"] == "stopped" and reviewed["last_report"] == previous
        with supervisor.owner(restored):
            replayed = supervisor.cycle(restored, clock=feed.clock)
        assert replayed["status"] == "paper_current" and replayed["last_report"] == previous
        bad = root / "tampered.zip"
        recovery.checked_copy(bundle, bad, recovery.MAX_BUNDLE)
        with bad.open("ab") as handle:
            handle.write(b"tampered")
        try:
            recovery.restore(bad, digest, binary, root / "bad-restore", clock=feed.clock)
        except supervisor.SupervisorError:
            assert not (root / "bad-restore").exists()
        else:
            raise AssertionError("Tampered bundle accepted")
        migration_checked = False
        if not partitioned:
            # Exercise the actual stopped v1 -> partitioned whole-session
            # migration, using the earlier independently audited bundle digest.
            with supervisor.owner(session):
                archive.reserve_file(session.stop_path)
                original = supervisor.read_state(session)
                original = supervisor.publish(
                    session, original, "stopped", "fixture_review", feed.clock
                )
            migrated_dir = root / "partition-migration"
            migration = recovery.migrate_partitioned(
                session, migrated_dir, receipt["report_sha256"], clock=feed.clock
            )
            assert migration["operator_review_required"]
            assert not migration["live_orders_enabled"]
            migrated = recovery.session_at(migrated_dir, binary, START, 3, partitioned=True)
            migrated_state = supervisor.read_state(migrated)
            assert migrated_state["status"] == "halted"
            assert migrated_state["last_report"] == recovery.expected_partition_report(previous)
            assert migrated.stop_path.is_file()
            assert archive.stop_requested(migrated.archive_path)
            assert supervisor.read_state(session) == original
            with supervisor.owner(migrated):
                assert supervisor.cycle(migrated, clock=feed.clock) == migrated_state

            # Resume ONLY the isolated synthetic candidate after explicit review.
            migrated.stop_path.unlink()
            Path(f"{migrated.archive_path}.STOP").unlink()
            reviewed = recovery.review_resume(
                migrated, migration["report_sha256"], clock=feed.clock
            )
            assert reviewed["status"] == "stopped"
            feed.count = BARS + 1
            assert (
                archive.sync_once(migrated.archive_path, fetch=feed.fetch, clock=feed.clock)
                == "caught_up"
            )
            with supervisor.owner(migrated):
                advanced = supervisor.cycle(migrated, clock=feed.clock)
            assert advanced["status"] == "paper_current", advanced["reason"]
            assert advanced["last_report"]["input_bar_count"] == BARS + 1
            assert advanced["last_report"]["session_sha256"] == previous["session_sha256"]
            assert supervisor.read_state(session) == original
            assert session.stop_path.is_file()
            migration_checked = True
        # Exercise the actual preparation and verification contracts against
        # this locked Rust executable before running the synthetic pilot.
        pilot_root = root / "pilot"
        backups = root / "pilot-backups"
        checkpoints = root / "pilot-checkpoints"
        backups.mkdir(mode=0o700)
        checkpoints.mkdir(mode=0o700)
        feed.count = 3
        prepared = workspace.prepare(
            pilot_root,
            template,
            recovery.sha_file(template, archive.MAX_BODY)["sha256"],
            binary,
            soak.binary_digest(binary),
            backups,
            checkpoints,
            start_ms=START,
            storage="partitioned" if partitioned else "sqlite",
            clock=feed.clock,
        )
        pilot_root = pilot_root.resolve(strict=True)
        manifest = pilot_root / workspace.MANIFEST
        manifest_sha = recovery.sha_file(manifest, workspace_verify.MAX_MANIFEST)["sha256"]
        # Small fixture floors exercise real filesystem measurement only.
        # They are not production storage recommendations or reservations.
        policy_path = root / "fixture-storage-policy.json"
        recovery.write_json(
            policy_path,
            {
                "version": 1,
                "mode": "paper_storage_budget",
                "roles": {
                    role: {"free_mib": 1, "free_inodes": 1}
                    for role in workspace_verify.storage_guard.ROLES
                },
            },
        )
        policy_sha = recovery.sha_file(
            policy_path, workspace_verify.storage_guard.MAX_POLICY_BYTES
        )["sha256"]
        checked_workspace = workspace_verify.verify(
            pilot_root,
            manifest_sha,
            storage_policy_path=policy_path,
            storage_policy_sha256=policy_sha,
            clock=feed.clock,
        )
        assert checked_workspace["storage_headroom_verified"] is True
        assert checked_workspace["storage_headroom"]["space_reserved"] is False
        assert checked_workspace["retention_failure_domains_verified"] is False
        assert checked_workspace["prepared_inputs_match"] is True
        assert checked_workspace["archive_empty_verified"] is True
        assert checked_workspace["configuration_sha256"] == prepared["configuration_sha256"]
        assert checked_workspace["startup_authorized"] is False
        pilot_session = supervisor.make_session(
            pilot_root / "archive.sqlite",
            pilot_root / "accounts",
            binary,
            pilot_root / "template.json",
            START,
            3,
            partitioned=partitioned,
        )
        evidence = pilot_root / "pilot.sqlite"
        first_pilot = pilot.run(
            pilot_session,
            evidence,
            backups,
            checkpoints,
            initialize=True,
            clock=feed.clock,
            fetch=feed.fetch,
        )
        assert first_pilot["paper_status"] == "paper_current"
        assert first_pilot["evidence"]["samples"] == 1
        assert not first_pilot["sampled_window_complete"]
        # Once the pilot has written real simulated state, a pristine-only
        # verification must refuse it without modifying the preparation receipt.
        try:
            workspace_verify.verify(pilot_root, manifest_sha, clock=feed.clock)
        except supervisor.SupervisorError as error:
            assert str(error) == "workspace_not_pristine"
        else:
            raise AssertionError("Used workspace accepted as pristine")
        assert recovery.sha_file(manifest, workspace_verify.MAX_MANIFEST)["sha256"] == manifest_sha
        feed.count = 4
        second_pilot = pilot.run(
            pilot_session, evidence, backups, checkpoints, clock=feed.clock, fetch=feed.fetch
        )
        assert second_pilot["paper_status"] == "paper_current"
        assert second_pilot["evidence"]["samples"] == 2
        assert second_pilot["evidence"]["sampling_gaps"] == 1
        anchor_dir = pilot.anchor_directory(pilot_session, checkpoints)
        assert pilot.anchor_path(anchor_dir, 2).is_file()
        assert (
            pilot.latest_anchor(pilot_session, evidence, anchor_dir, clock=feed.clock)[
                "head_sha256"
            ]
            == second_pilot["evidence"]["head_sha256"]
        )
        retained_path = root / "historical-evidence"
        retained_head = second_pilot["evidence"]["head_sha256"]
        retained_sha = retained.capture(
            pilot_session, evidence, checkpoints, retained_path, retained_head, clock=feed.clock
        )
        reviewed_evidence = retained.verify(
            retained_path, retained_sha, retained_head, clock=feed.clock
        )
        assert reviewed_evidence["samples"] == 2
        assert reviewed_evidence["receipt_sequence_verified"] is True
        assert reviewed_evidence["safe_to_submit"] is False
        assert reviewed_evidence["active_session_restore_supported"] is False
        interrupted_pilot_checked = verify_interrupted_pilot(
            pilot_session,
            evidence,
            backups,
            checkpoints,
            feed,
            second_pilot["evidence"],
        )
        # The unanchored observation in the crashed source must not affect
        # the previously completed portable evidence archive.
        assert (
            retained.verify(retained_path, retained_sha, retained_head, clock=feed.clock)
            == reviewed_evidence
        )
        return {
            "mode": "synthetic_paper_recovery_lab",
            "live_orders_enabled": False,
            "bars": BARS,
            "storage": "partitioned" if partitioned else "sqlite",
            "whole_session_migration_checked": migration_checked,
            "foreground_pilot_checked": True,
            "prepared_workspace_verified": True,
            "fixture_host_storage_headroom_verified": True,
            "used_workspace_refused_as_pristine": True,
            "interrupted_evidence_restart_checked": interrupted_pilot_checked,
            "portable_historical_evidence_checked": True,
            "simulated_interval": "1h",
            "session_sha256": previous["session_sha256"],
            "accounts": previous["accounts"],
            "checks": [
                "digest_pinned_workspace_preparation",
                "pristine_workspace_verification",
                "fixture_host_storage_headroom_check",
                "used_workspace_refusal",
                "four_staged_captures",
                "persistent_incremental_rust_stream",
                "read_only_audit_during_stream",
                "exact_rust_replay",
                "deep_operator_audit",
                "verified_bundle",
                "stopped_restore",
                "reviewed_resume",
                "tamper_refusal",
                "abrupt_exit_after_sample_commit",
                "unanchored_evidence_restart_halt",
                "prior_evidence_and_account_report_preserved",
                "portable_evidence_archive_replay_after_source_crash",
            ],
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--partitioned", action="store_true")
    args = parser.parse_args()
    print(archive.canonical(run(args.binary.resolve(strict=True), partitioned=args.partitioned)))


if __name__ == "__main__":
    main()
