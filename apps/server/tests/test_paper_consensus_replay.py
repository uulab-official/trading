"""Synthetic full-run offline reproducibility and tamper regressions."""

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from test_binance_history_evidence import zip_day
from test_paper_consensus_research import report

from tools import paper_consensus_replay as replay

C = replay.consensus
H = replay.history


def synthetic_download(symbol, interval, day, destination, *, cross_check_rest=False):
    raw = zip_day(day)
    name = H.filename(symbol, interval, day)
    sha = H.sha256(raw)

    def fetch(_symbol, _interval, _day, *, checksum_file):
        return f"{sha}  {name}\n".encode("ascii") if checksum_file else raw

    now = H.midnight(day) + H.DAY_MS + 5000
    bars = H.parse_day(raw, sha, symbol, interval, day)

    def rest(route, params):
        if route == "time":
            return {"serverTime": now}
        assert route == "klines"
        return [[row[0], *row[2:], row[1], "0", 0, "0", "0", "0"] for row in bars]

    return H.download_day(
        symbol,
        interval,
        day,
        destination,
        downloader=fetch,
        cross_check_rest=cross_check_rest,
        fetch=rest,
        clock=lambda: now,
    )


def synthetic_runner(_binary, command, args, _root):
    assert command == "paper-walk-forward"
    envelope = json.loads(Path(args[1]).read_text())
    candidate = envelope["scenario"]["strategies"][0]["id"]
    value = report([None] * C.HOURLY.folds, C.HOURLY)
    value["archive_head_sha256"] = envelope["archive_head_sha256"]
    value["range_end_sha256"] = envelope["range_end_sha256"]
    for fold in value["research"]["folds"]:
        fold["training_candidates"][0]["id"] = candidate
    return value, replay.archive.canonical(value).encode("ascii")


def qualifying_runner(*, blocked=False, exp=C.HOURLY):
    """Synthetic engine fixture; explicitly exercise both reserved decisions."""
    chosen = C.candidate_grid(exp)[0]["id"]
    start = H.midnight(exp.start) + exp.development_bars * exp.step
    end = start + exp.holdout_bars * exp.step - 1

    def runner(_binary, command, args, _root):
        envelope = json.loads(Path(args[1]).read_text())
        cfg = envelope["scenario"]
        candidate = cfg["strategies"][0]["id"]
        source = {
            "source": envelope["source"],
            "source_id": envelope["source_id"],
            "live_orders_enabled": False,
        }
        digests = {
            "archive_head_sha256": envelope["archive_head_sha256"],
            "range_end_sha256": envelope["range_end_sha256"],
        }
        if command == "paper-walk-forward":
            scores = [2 if candidate == chosen else None] * exp.folds
            value = report(scores, exp)
            value.update(source, **digests)
            for fold in value["research"]["folds"]:
                fold["training_candidates"][0]["id"] = candidate
                if fold["test_result"] is not None:
                    fold["selected_strategy"] = candidate
                    fold["test_result"]["id"] = candidate
        elif command == "paper-holdout-plan":
            assert len(cfg["bars"]) == exp.development_bars
            assert candidate == chosen
            value = {
                **source,
                "mode": "offline_paper_holdout_plan",
                "development_archive_head": digests["archive_head_sha256"],
                "development_range_end": digests["range_end_sha256"],
                "development_bar_count": exp.development_bars,
                "holdout_start_ms": start,
                "holdout_end_ms": end,
                "selected_strategy": chosen,
            }
        else:
            assert command == "paper-holdout-evaluate"
            assert len(cfg["bars"]) == exp.development_bars + exp.holdout_bars
            assert candidate == chosen
            plan_path = Path(args[args.index("--plan") + 1])
            plan_pin = args[args.index("--expected-plan-sha256") + 1]
            assert H.sha256(plan_path.read_bytes()) == plan_pin
            bps = -2 if blocked and cfg["execution"]["fee_bps"] == 20 else 2
            row = report([bps] * exp.folds, exp)["research"]["folds"][0]["test_result"]
            row["id"] = candidate
            value = {
                **source,
                **digests,
                "mode": "offline_paper_final_holdout",
                "selected_strategy": chosen,
                "holdout_start_ms": start,
                "holdout_end_ms": end,
                "holdout_result": row,
            }
        return value, replay.archive.canonical(value).encode("ascii")

    return runner


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "source"
        self.binary = Path(sys.executable)
        C.run(
            self.binary,
            self.source,
            downloader=synthetic_download,
            runner=synthetic_runner,
        )
        self.sha = H.sha256((self.source / "result.json").read_bytes())

    def test_recreates_full_no_candidate_bundle_without_network(self):
        with patch.object(H, "public_file", side_effect=AssertionError("network forbidden")):
            result = replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)
        self.assertTrue(result["identical_result_bytes"])
        self.assertEqual(result["replayed_days"], 56)
        self.assertFalse(result["public_data_redownloaded"])
        self.assertTrue(result["exact_bundle_inventory_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_reserved_data_cannot_be_requested_without_a_frozen_candidate(self):
        result_path = self.source / "result.json"
        result = json.loads(result_path.read_text())
        result["reserved_data_requested"] = True
        raw = replay.archive.canonical(result).encode("ascii")
        result_path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "bundle_selection_mismatch"):
            replay.replay(self.binary, self.source, H.sha256(raw), runner=synthetic_runner)

    def test_refuses_unexpected_file_even_when_all_expected_files_match(self):
        (self.source / "unexpected.json").write_text("{}", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "bundle_inventory_mismatch"):
            replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)

    def test_refuses_special_file_before_engine_runs(self):
        os.mkfifo(self.source / "unexpected.fifo")
        with self.assertRaisesRegex(ValueError, "unsafe_bundle_entry"):
            replay.replay(
                self.binary,
                self.source,
                self.sha,
                runner=lambda *_: self.fail("engine must not run"),
            )

    def test_refuses_symlink_directory_before_engine_runs(self):
        (self.source / "linked").symlink_to(self.source / "receipts", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "unsafe_bundle_entry"):
            replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)

    def test_refuses_wrong_external_result_digest(self):
        with self.assertRaises(ValueError):
            replay.replay(self.binary, self.source, "0" * 64, runner=synthetic_runner)

    def test_refuses_modified_source_zip(self):
        name = H.filename("BTCUSDT", "1h", C.HOURLY.start)
        path = self.source / "public-history" / name
        path.write_bytes(path.read_bytes() + b"changed")
        with self.assertRaises(ValueError):
            replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)

    def test_refuses_modified_report_even_when_result_digest_unchanged(self):
        path = self.source / "walk-ma-5-20-baseline.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)

    def test_refuses_symbolic_link_to_identical_source_bytes(self):
        name = H.filename("BTCUSDT", "1h", C.HOURLY.start)
        path = self.source / "public-history" / name
        copied = Path(self.temp.name) / "copy.zip"
        path.rename(copied)
        path.symlink_to(copied)
        with self.assertRaises(ValueError):
            replay.replay(self.binary, self.source, self.sha, runner=synthetic_runner)


class ReservedReplayTests(unittest.TestCase):
    def test_confirmation_profile_uses_its_own_candidate_grid_for_holdout(self):
        exp = C.CONFIRMED_CHANNEL
        engine = qualifying_runner(exp=exp)
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "confirmation"
            result = C.run(
                sys.executable,
                source,
                downloader=synthetic_download,
                runner=engine,
                experiment=exp,
            )
            self.assertEqual(result["selected_strategy"], "channel-control")
            self.assertIn("confirmation_comparison", result)
            pin = H.sha256((source / "result.json").read_bytes())
            verified = replay.replay(sys.executable, source, pin, runner=engine)
            self.assertEqual(verified["experiment"], exp.name)
            self.assertEqual(verified["replayed_days"], 63)
            self.assertFalse(verified["safe_to_submit"])

    def test_both_reserved_outcomes_reproduce_exactly(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked), tempfile.TemporaryDirectory() as temp:
                source = Path(temp) / "source"
                engine = qualifying_runner(blocked=blocked)
                downloaded = []

                def collect(symbol, interval, day, destination, *, cross_check_rest=False):
                    if cross_check_rest:
                        self.assertTrue((source / "screen.json").is_file())
                        self.assertTrue((source / "plan-baseline.json").is_file())
                        self.assertTrue((source / "plan-stress.json").is_file())
                    downloaded.append((day, cross_check_rest))
                    return synthetic_download(
                        symbol, interval, day, destination, cross_check_rest=cross_check_rest
                    )

                result = C.run(sys.executable, source, downloader=collect, runner=engine)
                self.assertEqual(len(downloaded), 63)
                self.assertEqual(downloaded[56], (C.HOURLY.start + timedelta(days=56), True))
                self.assertTrue(result["reserved_data_requested"])
                expected = "blocked" if blocked else "candidate_for_further_research_only"
                self.assertEqual(result["decision"], expected)
                self.assertFalse(result["safe_to_submit"])
                pin = H.sha256((source / "result.json").read_bytes())
                with patch.object(
                    H, "public_file", side_effect=AssertionError("network forbidden")
                ):
                    verified = replay.replay(sys.executable, source, pin, runner=engine)
                self.assertEqual(verified["replayed_days"], 63)
                self.assertTrue(verified["identical_result_bytes"])
                self.assertFalse(verified["rest_cross_check_repeated"])
                # A damaged retained plan must fail before rerunning the engine.
                plan = source / "plan-stress.json"
                plan.write_bytes(plan.read_bytes() + b" ")
                with self.assertRaises(ValueError):
                    replay.replay(sys.executable, source, pin, runner=engine)


if __name__ == "__main__":
    unittest.main()
