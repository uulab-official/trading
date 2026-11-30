"""Daily-file evidence tests with synthetic ZIP/REST data; no network."""

import io
import json
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive

SYMBOL = "BTCUSDT"
INTERVAL = "1h"
STEP = 3_600_000
BEFORE = date(2024, 12, 31)
AFTER = date(2025, 1, 1)


def raw_rows(day, interval=INTERVAL):
    step = archive.INTERVALS[interval]
    factor = 1000 if day >= history.MICROSECOND_START else 1
    rows = []
    for index in range(history.DAY_MS // step):
        stamp = history.midnight(day) + index * step
        rows.append(
            [
                str(stamp * factor),
                "100.00",
                "101.00",
                "99.00",
                "100.50",
                "20.00",
                str((stamp + step) * factor - 1),
                "2010",
                "10",
                "5",
                "502",
                "0",
            ]
        )
    return rows


def zip_day(day, *, rows=None, interval=INTERVAL, name=None, extra=False):
    buffer = io.BytesIO()
    filename = history.filename(SYMBOL, interval, day)
    payload = "\n".join(
        ",".join(row) for row in (raw_rows(day, interval) if rows is None else rows)
    )
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr(name or filename.removesuffix(".zip") + ".csv", payload + "\n")
        if extra:
            zipped.writestr("unexpected", "x")
    return buffer.getvalue()


class HistoryTests(unittest.TestCase):
    def parse(self, day, raw=None, interval=INTERVAL):
        raw = zip_day(day, interval=interval) if raw is None else raw
        return history.parse_day(raw, history.sha256(raw), SYMBOL, interval, day)

    def test_exact_timestamp_unit_transition_and_canonical_decimals(self):
        old = self.parse(BEFORE)
        new = self.parse(AFTER)
        self.assertEqual(len(old), 24)
        self.assertEqual(len(new), 24)
        self.assertEqual(old[-1][1] + 1, new[0][0])
        self.assertEqual(new[0][2:], ("100", "101", "99", "100.5", "20"))
        self.assertEqual(new[0][1], new[0][0] + STEP - 1)

    def test_wrong_unit_gap_invalid_ohlc_and_partial_days_refused(self):
        rows = raw_rows(AFTER)
        for changed in (
            rows[:-1],
            rows[1:] + rows[:1],
            [rows[0]] + rows,
            [[str(int(rows[0][0]) // 1000), *rows[0][1:]], *rows[1:]],
        ):
            with self.assertRaises(archive.ArchiveError):
                self.parse(AFTER, zip_day(AFTER, rows=changed))
        rows[0][2] = "99"
        with self.assertRaises(archive.ArchiveError):
            self.parse(AFTER, zip_day(AFTER, rows=rows))

    def test_checksum_and_fixed_single_member_shape(self):
        raw = zip_day(AFTER)
        name = history.filename(SYMBOL, INTERVAL, AFTER)
        expected = history.sha256(raw)
        self.assertEqual(history.checksum(f"{expected}  {name}\n".encode(), name), expected)
        for bad in (b"junk", f"{expected}  wrong.zip\n".encode()):
            with self.assertRaises(archive.ArchiveError):
                history.checksum(bad, name)
        with self.assertRaises(archive.ArchiveError):
            history.parse_day(raw, "0" * 64, SYMBOL, INTERVAL, AFTER)
        for invalid in (zip_day(AFTER, name="../bad.csv"), zip_day(AFTER, extra=True)):
            with self.assertRaises(archive.ArchiveError):
                self.parse(AFTER, invalid)

    def test_full_minute_day_rest_cross_check_pages_and_no_silent_difference(self):
        bars = self.parse(AFTER, interval="1m")
        now = history.midnight(AFTER) + history.DAY_MS + 5000
        calls = []

        def fetch(route, params):
            calls.append((route, params))
            if route == "time":
                return {"serverTime": now}
            index = (params["startTime"] - bars[0][0]) // 60_000
            return [
                [row[0], *row[2:], row[1], "0", 0, "0", "0", "0"]
                for row in bars[index : index + params["limit"]]
            ]

        self.assertEqual(
            history.verify_rest_day(bars, SYMBOL, "1m", AFTER, fetch=fetch, clock=lambda: now),
            now,
        )
        self.assertEqual(
            [params["limit"] for route, params in calls if route == "klines"], [1000, 440]
        )

        def changed(route, params):
            result = fetch(route, params)
            if route == "klines":
                result[0][5] = "19"
            return result

        with self.assertRaises(archive.ArchiveError):
            history.verify_rest_day(bars, SYMBOL, "1m", AFTER, fetch=changed, clock=lambda: now)

    def test_download_validates_before_publication_and_never_overwrites(self):
        raw = zip_day(AFTER)
        name = history.filename(SYMBOL, INTERVAL, AFTER)
        expected = history.sha256(raw)
        now = history.midnight(AFTER) + history.DAY_MS + 5000

        def download(symbol, interval, day, *, checksum_file):
            self.assertEqual((symbol, interval, day), (SYMBOL, INTERVAL, AFTER))
            return f"{expected}  {name}\n".encode() if checksum_file else raw

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dest = root / "day"
            receipt = history.download_day(
                SYMBOL, INTERVAL, AFTER, dest, downloader=download, clock=lambda: now
            )
            self.assertEqual(receipt["sha256"], expected)
            self.assertFalse(receipt["rest_same_provider_cross_checked"])
            self.assertEqual((dest / name).read_bytes(), raw)
            with self.assertRaises(archive.ArchiveError):
                history.download_day(
                    SYMBOL, INTERVAL, AFTER, dest, downloader=download, clock=lambda: now
                )

            def corrupted(*args, checksum_file):
                return download(*args, checksum_file=checksum_file) if checksum_file else b"corrupt"

            with self.assertRaises(archive.ArchiveError):
                history.download_day(
                    SYMBOL,
                    INTERVAL,
                    AFTER,
                    root / "bad",
                    downloader=corrupted,
                    clock=lambda: now,
                )
            self.assertFalse((root / "bad").exists())

    def test_pinned_manifest_export_across_unit_change_and_tail_tamper(self):
        template = {
            "version": 1,
            "timeframe": INTERVAL,
            "market": {"base_asset": "BTC"},
            "account": {"quote_asset": "USDT"},
            "bars": [],
        }
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            days = []
            for day in (BEFORE, AFTER):
                raw = zip_day(day)
                (root / history.filename(SYMBOL, INTERVAL, day)).write_bytes(raw)
                days.append({"date": day.isoformat(), "sha256": history.sha256(raw)})
            manifest = root / "manifest.json"
            data = {"version": 1, "symbol": SYMBOL, "interval": INTERVAL, "days": days}
            raw = json.dumps(data).encode()
            manifest.write_bytes(raw)
            expected = history.sha256(raw)
            args = (manifest, expected, root, template)
            kwargs = {"start_open_ms": history.midnight(BEFORE) + 23 * STEP, "count": 2}
            result = history.export_research(*args, **kwargs)
            self.assertEqual(result["source"], history.SOURCE)
            self.assertEqual(len(result["scenario"]["bars"]), 2)
            self.assertEqual(result["scenario"]["bars"][1]["open_ms"], history.midnight(AFTER))
            self.assertEqual(template["bars"], [])
            self.assertNotEqual(result["archive_head_sha256"], result["range_end_sha256"])
            self.assertEqual(history.export_research(*args, **kwargs), result)
            (root / history.filename(SYMBOL, INTERVAL, AFTER)).write_bytes(b"corrupt")
            with self.assertRaises(archive.ArchiveError):
                history.export_research(*args, **kwargs)

    def test_manifest_gap_and_untrusted_digest_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "manifest.json"
            data = {
                "version": 1,
                "symbol": SYMBOL,
                "interval": INTERVAL,
                "days": [
                    {"date": BEFORE.isoformat(), "sha256": "a" * 64},
                    {"date": "2025-01-02", "sha256": "b" * 64},
                ],
            }
            raw = json.dumps(data).encode()
            path.write_bytes(raw)
            with self.assertRaises(archive.ArchiveError):
                history.read_manifest(path, history.sha256(raw))
            with self.assertRaises(archive.ArchiveError):
                history.read_manifest(path, "0" * 64)

    def test_download_requires_explicit_opt_in_and_fixed_public_url(self):
        with self.assertRaises(SystemExit):
            history.main(
                [
                    "download-day",
                    "--symbol",
                    SYMBOL,
                    "--interval",
                    INTERVAL,
                    "--date",
                    AFTER.isoformat(),
                    "--destination",
                    "unused",
                ]
            )
        with patch.object(history, "build_opener") as factory:
            response = factory.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b"fixture"
            history.public_file(SYMBOL, INTERVAL, AFTER, checksum_file=True)
            request = factory.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(
                request.full_url,
                f"{history.HOST}/data/spot/daily/klines/{SYMBOL}/{INTERVAL}/"
                f"{history.filename(SYMBOL, INTERVAL, AFTER)}.CHECKSUM",
            )
            self.assertIsNone(request.get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
