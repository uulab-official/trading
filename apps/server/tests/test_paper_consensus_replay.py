"""Synthetic full-run offline reproducibility and tamper regressions."""

import json
import sys
import tempfile
import unittest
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

    assert not cross_check_rest
    return H.download_day(
        symbol,
        interval,
        day,
        destination,
        downloader=fetch,
        clock=lambda: H.midnight(day) + H.DAY_MS + 5000,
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
            result = replay.replay(
                self.binary, self.source, self.sha, runner=synthetic_runner
            )
        self.assertTrue(result["identical_result_bytes"])
        self.assertEqual(result["replayed_days"], 56)
        self.assertFalse(result["public_data_redownloaded"])
        self.assertFalse(result["safe_to_submit"])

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


if __name__ == "__main__":
    unittest.main()
