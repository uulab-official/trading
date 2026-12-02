"""Replay a retained fixed public PAPER research bundle without market requests."""

import argparse
import json
import os
import stat
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive
from tools import binance_public_research_suite as suite
from tools import binance_public_research_trial as study
from tools import binance_testnet_readonly as evidence
from tools import paper_consensus_research as consensus

MAX_JSON = 8 * 1024 * 1024
MAX_RECEIPT = 16 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_BUNDLE_BYTES = 256 * 1024 * 1024
MAX_BUNDLE_ENTRIES = 5 * history.MAX_DAYS + 128
PROFILES = {
    profile.name: profile
    for profile in (
        consensus.HOURLY,
        consensus.FOUR_HOUR,
        consensus.MATCHED_BTC,
        consensus.MATCHED_ETH,
    )
}


def require(condition, reason):
    consensus.require(condition, reason)


def directory(path):
    path = Path(path)
    require(stat.S_ISDIR(path.lstat().st_mode), "unsafe_bundle_directory")
    return path.resolve(strict=True)


def read_file(path, expected=None, *, limit=MAX_JSON):
    raw = evidence.read_evidence_bytes(path, expected)
    require(len(raw) <= limit, "bundle_file_size")
    return raw


def read_object(path, expected=None, *, limit=MAX_JSON):
    raw = read_file(path, expected, limit=limit)
    value = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(isinstance(value, dict), "wrong_bundle_object")
    require(archive.canonical(value).encode("ascii") == raw, "noncanonical_bundle_object")
    return value


def manifest_days(root, name, sha, experiment, count):
    data = read_object(root / name, sha, limit=history.MAX_MANIFEST)
    require(
        set(data) == {"version", "symbol", "interval", "days"}
        and type(data["version"]) is int
        and data["version"] == 1
        and data["symbol"] == experiment.symbol
        and data["interval"] == experiment.interval,
        "bundle_manifest_identity",
    )
    days = data["days"]
    require(isinstance(days, list) and len(days) == count, "bundle_manifest_count")
    pairs = []
    for i, row in enumerate(days):
        day = experiment.start + timedelta(days=i)
        require(
            isinstance(row, dict)
            and set(row) == {"date", "sha256"}
            and row["date"] == day.isoformat(),
            "bundle_manifest_date",
        )
        pairs.append((day, history.digest_text(row["sha256"])))
    return pairs


class RetainedDays:
    """Inject only the expected retained files; no live download fallback."""

    def __init__(self, root, experiment, days, receipts):
        self.raw = directory(root / "public-history")
        self.receipts = directory(root / "receipts")
        self.experiment = experiment
        self.days = list(days)
        require(isinstance(receipts, dict), "wrong_bundle_receipts")
        self.pins = {day: history.digest_text(pin) for day, pin in receipts.items()}
        require(
            len(self.days) == len(self.pins)
            and set(self.pins) == {day.isoformat() for day, _ in self.days},
            "bundle_receipt_scope",
        )
        self.index = 0
        self.total_bytes = 0

    def __call__(self, symbol, interval, day, destination, *, cross_check_rest=False):
        exp = self.experiment
        require(
            self.index < len(self.days)
            and self.days[self.index][0] == day
            and (symbol, interval) == (exp.symbol, exp.interval)
            and cross_check_rest is (self.index >= exp.development_days),
            "unexpected_replay_source_request",
        )
        expected = self.days[self.index][1]
        name = history.filename(symbol, interval, day)
        key = day.isoformat()
        receipt = read_object(self.receipts / f"{key}.json", self.pins[key], limit=MAX_RECEIPT)
        capture = directory(self.raw / f"capture-{key}")
        duplicate = read_object(capture / "receipt.json", self.pins[key], limit=MAX_RECEIPT)
        require(duplicate == receipt, "bundle_receipt_mismatch")
        checksum = read_file(capture / f"{name}.CHECKSUM", receipt["checksum_sha256"], limit=1024)
        require(history.checksum(checksum, name) == expected, "bundle_checksum_mismatch")
        raw = read_file(self.raw / name, expected, limit=history.MAX_ZIP)
        self.total_bytes += len(raw)
        require(self.total_bytes <= MAX_SOURCE_BYTES, "bundle_source_capacity")
        bars = history.parse_day(raw, expected, symbol, interval, day)
        require(
            receipt["version"] == 1
            and receipt["mode"] == "public_daily_history_download"
            and receipt["live_orders_enabled"] is False
            and receipt["exchange_authentication_verified"] is False
            and receipt["identity"] == history.identity(symbol, interval)
            and receipt["date"] == key
            and receipt["filename"] == name
            and receipt["sha256"] == expected
            and receipt["bars"] == len(bars)
            and receipt["timestamp_unit"] == ("us" if day >= history.MICROSECOND_START else "ms")
            and receipt["first_open_ms"] == bars[0][0]
            and receipt["last_open_ms"] == bars[-1][0]
            and receipt["rest_same_provider_cross_checked"] is cross_check_rest
            and (
                type(receipt["rest_server_ms"]) is int
                and receipt["rest_server_ms"] >= history.midnight(day) + history.DAY_MS
                if cross_check_rest
                else receipt["rest_server_ms"] is None
            ),
            "bundle_receipt_identity",
        )
        destination = Path(destination)
        destination.mkdir(mode=0o700)
        history.write_new(destination / name, raw)
        history.write_new(destination / f"{name}.CHECKSUM", checksum)
        history.write_new(destination / "receipt.json", archive.canonical(receipt).encode("ascii"))
        history.sync_directory(destination)
        self.index += 1
        return receipt


def inventory(root):
    """Bounded, no-follow inventory of a stable private bundle directory."""
    root = directory(root)
    pending = [root]
    entries = {}
    total = 0
    while pending:
        parent = pending.pop()
        with os.scandir(parent) as children:
            for entry in children:
                path = Path(entry.path)
                relative = path.relative_to(root)
                require(
                    len(entries) < MAX_BUNDLE_ENTRIES and len(relative.parts) <= 3,
                    "bundle_inventory_capacity",
                )
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    entries[relative] = ("directory", 0)
                    pending.append(path)
                else:
                    require(
                        stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                        "unsafe_bundle_entry",
                    )
                    require(0 < info.st_size <= MAX_JSON, "bundle_inventory_file_size")
                    total += info.st_size
                    require(total <= MAX_BUNDLE_BYTES, "bundle_inventory_byte_capacity")
                    entries[relative] = ("file", info.st_size)
    return entries


def compare_recreated(source, recreated):
    """Require the complete path inventory and all recreated bytes to match."""
    generated = inventory(recreated)
    require(inventory(source) == generated, "bundle_inventory_mismatch")
    files = 0
    for relative, (kind, _) in sorted(generated.items()):
        if kind == "directory":
            continue
        target = source
        for part in relative.parts[:-1]:
            target = directory(target / part)
        raw = read_file(recreated / relative)
        read_file(target / relative.name, history.sha256(raw))
        files += 1
    require(0 < files <= 4 * history.MAX_DAYS + 100, "bundle_file_count")
    require(inventory(source) == generated, "bundle_inventory_changed")
    return files


def validate_decision(source, result, screen, exp):
    """Reject inconsistent reserved-period decisions before local replay."""
    selected = result["selected_strategy"]
    reserved = result["reserved_data_requested"]
    require(type(reserved) is bool, "invalid_reserved_flag")
    require(
        screen["selected_strategy"] == selected
        and reserved is (selected is not None),
        "bundle_selection_mismatch",
    )
    plans = screen["holdout_plan_sha256"]
    require(isinstance(plans, dict), "bundle_plan_scope")
    if not reserved:
        require(
            not plans and result["decision"] == "cash_reference_no_candidate",
            "bundle_no_candidate_mismatch",
        )
        require(
            not any(key in result for key in ("holdout", "holdout_bars", "full_manifest_sha256")),
            "unexpected_reserved_evidence",
        )
        return False
    require(
        selected in [item["id"] for item in consensus.CANDIDATES]
        and screen["ranked_best"] == selected
        and set(plans) == set(consensus.COSTS)
        and set(result["holdout"]) == set(consensus.COSTS)
        and result["holdout_bars"] == exp.holdout_bars,
        "bundle_holdout_scope",
    )
    start = history.midnight(exp.start) + exp.development_bars * exp.step
    end = start + exp.holdout_bars * exp.step - 1
    passed = []
    for profile in consensus.COSTS:
        plan = json.loads(
            read_file(source / f"plan-{profile}.json", plans[profile]),
            object_pairs_hook=archive.unique_object,
        )
        require(
            plan["mode"] == "offline_paper_holdout_plan"
            and plan["live_orders_enabled"] is False
            and plan["selected_strategy"] == selected
            and plan["source"] == history.SOURCE
            and plan["source_id"] == exp.source_id
            and plan["development_bar_count"] == exp.development_bars
            and plan["holdout_start_ms"] == start
            and plan["holdout_end_ms"] == end,
            "bundle_holdout_plan_mismatch",
        )
        row = result["holdout"][profile]
        read_file(source / f"holdout-{profile}.json", row["report_sha256"])
        meets = consensus.holdout_pass(row)
        require(row["thresholds_met"] is meets, "bundle_holdout_threshold_mismatch")
        passed.append(meets)
    decision = "candidate_for_further_research_only" if all(passed) else "blocked"
    require(result["decision"] == decision, "bundle_holdout_decision_mismatch")
    return True


def replay(binary, source, expected_result_sha256, *, runner=study.run_research):
    source = directory(source)
    initial_inventory = inventory(source)
    result = read_object(source / "result.json", expected_result_sha256)
    require(
        result["mode"] == "fixed_dual_cost_paper_research"
        and result["retained_public_history"] is True
        and all(result[k] is False for k in consensus.SAFETY),
        "unsupported_replay_result",
    )
    exp = PROFILES[result["experiment"]]
    consensus.validate_experiment(exp)
    require(
        result["symbol"] == exp.symbol
        and result["interval"] == exp.interval
        and result["development_bars"] == exp.development_bars,
        "bundle_profile_mismatch",
    )
    experiment = read_object(source / "experiment.json", result["experiment_sha256"])
    screen = read_object(source / "screen.json", result["screen_sha256"])
    require(
        experiment["experiment"] == exp.name
        and experiment["symbol"] == exp.symbol
        and experiment["start"] == exp.start.isoformat()
        and screen["experiment_sha256"] == result["experiment_sha256"],
        "bundle_experiment_mismatch",
    )
    binary = Path(binary).resolve(strict=True)
    require(not binary.is_relative_to(source), "bundle_supplied_binary")
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_replay_binary")
    # An operator-trusted local executable is mandatory; never execute a file
    # supplied by the evidence bundle. Matching hashes alone are not trust.
    require(
        suite.executable_digest(binary) == experiment["binary_sha256"],
        "bundle_binary_mismatch",
    )
    development = manifest_days(
        source,
        "development-manifest.json",
        screen["development_manifest_sha256"],
        exp,
        exp.development_days,
    )
    reserved = validate_decision(source, result, screen, exp)
    days = development
    if reserved:
        days = manifest_days(
            source,
            "full-manifest.json",
            result["full_manifest_sha256"],
            exp,
            exp.development_days + exp.holdout_days,
        )
        require(days[: exp.development_days] == development, "bundle_prefix_mismatch")
    retained = RetainedDays(source, exp, days, result["receipt_sha256"])
    with tempfile.TemporaryDirectory(prefix="offline-paper-bundle-") as temp:
        recreated = Path(temp) / "research"
        consensus.run(binary, recreated, downloader=retained, runner=runner, experiment=exp)
        require(retained.index == len(days), "incomplete_bundle_replay")
        # The result externally pinned by the caller must reproduce exactly.
        read_object(recreated / "result.json", expected_result_sha256)
        files = compare_recreated(source, recreated)
        require(inventory(source) == initial_inventory, "bundle_inventory_changed")
    return {
        **consensus.SAFETY,
        "version": 1,
        "mode": "offline_retained_paper_replay",
        "experiment": exp.name,
        "symbol": exp.symbol,
        "result_sha256": expected_result_sha256,
        "replayed_days": len(days),
        "verified_files": files,
        "source_bytes": retained.total_bytes,
        "identical_result_bytes": True,
        "public_data_redownloaded": False,
        "rest_cross_check_repeated": False,
        "source_authenticity_independently_proven": False,
        "unexpected_extra_source_files_checked": True,
        "exact_bundle_inventory_verified": True,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--expected-result-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = replay(args.binary, args.source, args.expected_result_sha256)
        print(archive.canonical(result))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Offline paper bundle refused; preserve the original evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
