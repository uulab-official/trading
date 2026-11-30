"""Pinned Binance Spot daily-file research evidence. Never accesses private APIs.

Download is explicit, public GET only. Local export checks independently
retained ZIP digests and never creates or advances paper accounts.
"""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import sys
import zipfile
from datetime import date
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive

SOURCE = "binance-spot-daily-file-v1"
HOST = "https://data.binance.vision"
DAY_MS = 86_400_000
MICROSECOND_START = date(2025, 1, 1)
FIRST_DATE = date(2017, 1, 1)
EPOCH = date(1970, 1, 1)
MAX_ZIP = 4 * 1024 * 1024
MAX_CSV = 8 * 1024 * 1024
MAX_MANIFEST = 128 * 1024
MAX_DAYS = 366
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
UINT = re.compile(r"[0-9]{1,19}\Z")


def require(condition, reason):
    if not condition:
        raise archive.ArchiveError(reason)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def digest_text(value):
    require(isinstance(value, str) and DIGEST.fullmatch(value), "invalid_expected_digest")
    return value


def parse_date(value):
    require(isinstance(value, str) and DATE.fullmatch(value), "invalid_archive_date")
    result = date.fromisoformat(value)
    require(FIRST_DATE <= result < date(2100, 1, 1), "unsupported_archive_date")
    return result


def midnight(day):
    return (day - EPOCH).days * DAY_MS


def uint(value):
    require(isinstance(value, str) and UINT.fullmatch(value), "invalid_csv_integer")
    return int(value)


def identity(symbol, interval):
    require(isinstance(symbol, str) and archive.SYMBOL.fullmatch(symbol), "invalid_symbol")
    require(interval in archive.INTERVALS, "unsupported_daily_interval")
    require(DAY_MS % archive.INTERVALS[interval] == 0, "nonintegral_daily_interval")
    return {"source": SOURCE, "symbol": symbol, "interval": interval}


def filename(symbol, interval, day):
    identity(symbol, interval)
    require(type(day) is date, "invalid_archive_date")
    return f"{symbol}-{interval}-{day.isoformat()}.zip"


def checksum(raw, expected_name):
    require(len(raw) <= 1024, "oversized_checksum")
    text = raw.decode("ascii")
    match = re.fullmatch(r"([0-9a-f]{64})[ \t]+\*?" + re.escape(expected_name) + r"\r?\n?", text)
    require(match is not None, "invalid_checksum_file")
    return match.group(1)


def read_regular(path, max_bytes):
    path = Path(path)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_history_file")
    with path.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    require(0 < len(raw) <= max_bytes, "history_file_size")
    return raw


def parse_day(raw, expected_sha256, symbol, interval, day):
    """Read the exact named CSV without extraction; require one complete UTC day."""
    name = filename(symbol, interval, day)
    require(0 < len(raw) <= MAX_ZIP, "history_zip_size")
    require(sha256(raw) == digest_text(expected_sha256), "history_zip_digest_mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as zipped:
        members = zipped.infolist()
        require(len(members) == 1, "unexpected_history_zip_members")
        member = members[0]
        require(
            member.filename == name.removesuffix(".zip") + ".csv"
            and not member.is_dir()
            and stat.S_IFMT(member.external_attr >> 16) in (0, stat.S_IFREG)
            and not member.flag_bits & 1
            and member.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            and 0 < member.file_size <= MAX_CSV,
            "invalid_history_zip_member",
        )
        with zipped.open(member) as handle:
            payload = handle.read(MAX_CSV + 1)
        require(len(payload) == member.file_size, "history_csv_size_mismatch")
    step = archive.INTERVALS[interval]
    start = midnight(day)
    expected_count = DAY_MS // step
    microseconds = day >= MICROSECOND_START
    factor = 1000 if microseconds else 1
    bars = []
    for row in csv.reader(io.StringIO(payload.decode("ascii"), newline=""), strict=True):
        index = len(bars)
        require(index < expected_count and len(row) == 12, "invalid_history_csv_shape")
        stamp = start + index * step
        end = stamp + step - 1
        require(
            uint(row[0]) == stamp * factor and uint(row[6]) == (stamp + step) * factor - 1,
            "invalid_history_csv_timestamp",
        )
        normalized = archive.validated_bar((stamp, end, *row[1:6]), step)
        # Other documented columns do not enter the paper fill model, but
        # reject malformed totals instead of treating arbitrary CSV as klines.
        archive.decimal_text(row[7])
        uint(row[8])
        archive.decimal_text(row[9])
        archive.decimal_text(row[10])
        archive.decimal_text(row[11])
        bars.append(normalized)
    require(len(bars) == expected_count, "incomplete_history_day")
    return bars


def public_file(symbol, interval, day, *, checksum_file=False, opener=None):
    name = filename(symbol, interval, day)
    suffix = ".CHECKSUM" if checksum_file else ""
    limit = 1024 if checksum_file else MAX_ZIP
    url = f"{HOST}/data/spot/daily/klines/{symbol}/{interval}/{name}{suffix}"
    client = opener or build_opener(ProxyHandler({}), archive.NoRedirect())
    request = Request(url, method="GET", headers={"Accept": "application/octet-stream"})
    try:
        with client.open(request, timeout=10) as response:
            require(response.status == 200, "public_history_http_refused")
            raw = response.read(limit + 1)
    except (HTTPError, URLError, OSError):
        raise archive.ArchiveError("public_history_download_refused") from None
    require(0 < len(raw) <= limit, "public_history_response_size")
    return raw


def verify_rest_day(bars, symbol, interval, day, *, fetch=archive.public_get, clock=archive.now_ms):
    """Compare the whole day against public REST, not an independent vendor."""
    identity(symbol, interval)
    step = archive.INTERVALS[interval]
    server = archive.read_clock(fetch, clock)
    start = midnight(day)
    require(
        start + DAY_MS + archive.CLOSE_GRACE_MS <= server,
        "history_day_not_closed",
    )
    require(len(bars) == DAY_MS // step, "incomplete_history_day")
    for index in range(0, len(bars), 1000):
        count = min(1000, len(bars) - index)
        first = start + index * step
        raw = fetch(
            "klines",
            {
                "symbol": symbol,
                "interval": interval,
                "startTime": first,
                "endTime": first + count * step - 1,
                "limit": count,
                "timeZone": "0",
            },
        )
        require(
            archive.parse_page(raw, first, count, step) == bars[index : index + count],
            "daily_file_rest_disagreement",
        )
    return server


def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def download_day(
    symbol,
    interval,
    day,
    destination,
    *,
    cross_check_rest=False,
    downloader=public_file,
    fetch=archive.public_get,
    clock=archive.now_ms,
):
    """Validate both source files before publishing a new private candidate."""
    name = filename(symbol, interval, day)
    destination = Path(destination)
    destination = destination.parent.resolve(strict=True) / destination.name
    require(not os.path.lexists(destination), "history_destination_exists")
    require(midnight(day) + DAY_MS <= clock(), "history_day_not_closed")
    source_checksum = downloader(symbol, interval, day, checksum_file=True)
    expected = checksum(source_checksum, name)
    raw = downloader(symbol, interval, day, checksum_file=False)
    bars = parse_day(raw, expected, symbol, interval, day)
    verified_ms = None
    if cross_check_rest:
        verified_ms = verify_rest_day(bars, symbol, interval, day, fetch=fetch, clock=clock)
    receipt = {
        "version": 1,
        "mode": "public_daily_history_download",
        "live_orders_enabled": False,
        "identity": identity(symbol, interval),
        "date": day.isoformat(),
        "filename": name,
        "sha256": expected,
        "checksum_sha256": sha256(source_checksum),
        "timestamp_unit": "us" if day >= MICROSECOND_START else "ms",
        "bars": len(bars),
        "first_open_ms": bars[0][0],
        "last_open_ms": bars[-1][0],
        "rest_same_provider_cross_checked": verified_ms is not None,
        "rest_server_ms": verified_ms,
        "exchange_authentication_verified": False,
    }
    destination.mkdir(mode=0o700)
    write_new(destination / name, raw)
    write_new(destination / f"{name}.CHECKSUM", source_checksum)
    # The receipt appears only after verified bytes were written.
    write_new(destination / "receipt.json", archive.canonical(receipt).encode("ascii"))
    sync_directory(destination)
    sync_directory(destination.parent)
    return receipt


def read_manifest(path, expected_sha256):
    raw = read_regular(path, MAX_MANIFEST)
    require(sha256(raw) == digest_text(expected_sha256), "history_manifest_digest_mismatch")
    data = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(
        isinstance(data, dict)
        and set(data) == {"version", "symbol", "interval", "days"}
        and type(data["version"]) is int
        and data["version"] == 1,
        "invalid_history_manifest",
    )
    cfg = identity(data["symbol"], data["interval"])
    days = data["days"]
    require(isinstance(days, list) and 1 <= len(days) <= MAX_DAYS, "history_day_count")
    total = len(days) * (DAY_MS // archive.INTERVALS[cfg["interval"]])
    require(total <= archive.MAX_RESEARCH_BARS, "history_research_bar_capacity")
    previous = None
    pinned = []
    for item in days:
        require(
            isinstance(item, dict) and set(item) == {"date", "sha256"},
            "invalid_history_manifest_day",
        )
        day = parse_date(item["date"])
        require(previous is None or (day - previous).days == 1, "history_manifest_gap")
        previous = day
        pinned.append((day, digest_text(item["sha256"])))
    return cfg, pinned


def export_research(
    manifest,
    expected_sha256,
    directory,
    template,
    *,
    start_open_ms,
    count,
):
    """Export a fixed range from a pinned complete-day set; no network or DB writes."""
    cfg, days = read_manifest(manifest, expected_sha256)
    directory = Path(directory)
    require(directory.is_dir() and not directory.is_symlink(), "invalid_history_directory")
    directory = directory.resolve(strict=True)
    step = archive.INTERVALS[cfg["interval"]]
    require(
        type(count) is int and 2 <= count <= archive.MAX_RESEARCH_BARS,
        "invalid_research_count",
    )
    require(
        type(start_open_ms) is int
        and start_open_ms % step == 0
        and start_open_ms >= midnight(days[0][0])
        and start_open_ms + count * step <= midnight(days[-1][0]) + DAY_MS,
        "research_range_outside_history",
    )
    end = start_open_ms + (count - 1) * step
    head = archive.digest("daily-file-research-genesis-v1", cfg, expected_sha256)
    range_end = None
    selected = []
    for day, expected in days:
        name = filename(cfg["symbol"], cfg["interval"], day)
        raw = read_regular(directory / name, MAX_ZIP)
        bars = parse_day(raw, expected, cfg["symbol"], cfg["interval"], day)
        head = archive.digest("daily-file-research-source-v1", head, day.isoformat(), expected)
        for row in bars:
            head = archive.digest("daily-file-research-bar-v1", head, row)
            if start_open_ms <= row[0] <= end:
                selected.append(
                    dict(
                        zip(
                            ("open_ms", "open", "high", "low", "close", "volume"),
                            (row[0], *row[2:]),
                        )
                    )
                )
            if row[0] == end:
                range_end = head
    require(len(selected) == count and range_end is not None, "incomplete_history_range")
    return {
        "version": 1,
        "source": SOURCE,
        "source_id": archive.digest("daily-file-research-identity-v1", cfg),
        "archive_head_sha256": head,
        "range_end_sha256": range_end,
        "scenario": archive.scenario_from_template(cfg, selected, template),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    download = sub.add_parser("download-day")
    download.add_argument("--allow-public-download", action="store_true", required=True)
    download.add_argument("--symbol", required=True)
    download.add_argument("--interval", choices=archive.INTERVALS, required=True)
    download.add_argument("--date", required=True)
    download.add_argument("--destination", type=Path, required=True)
    download.add_argument("--cross-check-rest", action="store_true")
    export = sub.add_parser("research-export")
    export.add_argument("--manifest", type=Path, required=True)
    export.add_argument("--expected-manifest-sha256", required=True)
    export.add_argument("--directory", type=Path, required=True)
    export.add_argument("--template", type=Path, required=True)
    export.add_argument("--start-open-ms", type=int, required=True)
    export.add_argument("--count", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "download-day":
            result = download_day(
                args.symbol,
                args.interval,
                parse_date(args.date),
                args.destination,
                cross_check_rest=args.cross_check_rest,
            )
        else:
            result = export_research(
                args.manifest,
                args.expected_manifest_sha256,
                args.directory,
                archive.read_template(args.template),
                start_open_ms=args.start_open_ms,
                count=args.count,
            )
        print(archive.canonical(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except (
        archive.ArchiveError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        UnicodeError,
        csv.Error,
        zipfile.BadZipFile,
        RuntimeError,
        sqlite3.Error,
    ):
        parser.exit(2, "Public history evidence refused; no order or account change made.\n")


if __name__ == "__main__":
    raise SystemExit(main())
