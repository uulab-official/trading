"""Continuous-account diagnostics on previously examined hourly paper data."""

import argparse
import copy
import json
import os
import subprocess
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
from tools import paper_consensus_research as consensus

MODE = "continuous_development_paper_comparison"
MAX_REPORT = 8 * 1024 * 1024


def require(condition, reason):
    consensus.require(condition, reason)


def continuous_input(development, profile):
    """Use exactly the original fold test union with only prior warmup."""
    require(profile in consensus.COSTS, "unsupported_cost_profile")
    result = copy.deepcopy(development)
    cfg = result["scenario"]
    require(len(cfg["bars"]) == consensus.DEV_BARS, "wrong_development_count")
    require(cfg["timeframe"] == "1h", "wrong_timeframe")
    cfg["bars"] = cfg["bars"][consensus.TRAIN :]
    cfg["warmup_bars"] = consensus.WARMUP
    cfg["strategies"] = copy.deepcopy(consensus.CANDIDATES)
    fee, slip = consensus.COSTS[profile]
    cfg["execution"].update(fee_bps=fee, slippage_bps=slip)
    return result


def summarize(report, envelope):
    require(
        report["mode"] == "offline_paper_continuous_research"
        and report["live_orders_enabled"] is False
        and report["safe_to_submit"] is False
        and report["input_bar_count"] == len(envelope["scenario"]["bars"])
        and all(
            report[k] == envelope[k]
            for k in ("source", "source_id", "archive_head_sha256", "range_end_sha256")
        ),
        "continuous_provenance_mismatch",
    )
    cfg = envelope["scenario"]
    replay = report["replay"]
    start = history.midnight(consensus.START) + (consensus.WARMUP + consensus.TRAIN) * consensus.STEP
    count = consensus.FOLDS * consensus.TEST
    end = start + count * consensus.STEP - 1
    require(
        replay["mode"] == "offline_paper_replay"
        and replay["base_asset"] == cfg["market"]["base_asset"]
        and replay["quote_asset"] == cfg["account"]["quote_asset"]
        and replay["quote_scale"] == cfg["quote_scale"]
        and replay["warmup_bars"] == consensus.WARMUP
        and replay["evaluation_start_ms"] == start
        and replay["evaluation_end_ms"] == end
        and [row["id"] for row in replay["results"]] == [row["id"] for row in cfg["strategies"]],
        "continuous_scope_mismatch",
    )
    rows = []
    for row in replay["results"]:
        metrics = consensus.metrics(row, row["id"])
        initial = row["initial_cash_atoms"]
        equity = row["final_equity_atoms"]
        cash = consensus.integer(row["final_cash_atoms"], 0)
        realized = consensus.integer(row["realized_pnl_atoms"])
        unrealized = consensus.integer(row["unrealized_pnl_atoms"])
        lots = consensus.integer(row["remaining_lots"], 0)
        require(
            equity == initial + realized + unrealized
            and cash <= equity
            and (lots != 0 or (cash == equity and unrealized == 0)),
            "continuous_account_mismatch",
        )
        curve = row["equity_curve"]
        require(len(curve) == count, "continuous_curve_count")
        for i, point in enumerate(curve):
            require(
                point["at_ms"] == start + (i + 1) * consensus.STEP - 1,
                "continuous_curve_time",
            )
            consensus.integer(point["equity_atoms"], 0)
            consensus.integer(point["drawdown_bps"], 0, metrics["drawdown_bps"])
        require(curve[-1]["equity_atoms"] == equity, "continuous_curve_equity")
        attempts = row["attempts"]
        fees = sum(consensus.integer(item["fee_atoms"], 0) for item in attempts)
        fills = sum(consensus.integer(item["filled_lots"], 0) > 0 for item in attempts)
        require(
            fees == metrics["fees_atoms"] and fills == metrics["fills"],
            "continuous_attempt_totals",
        )
        rows.append(
            {
                "id": row["id"],
                **metrics,
                "initial_cash_atoms": initial,
                "final_cash_atoms": cash,
                "final_marked_equity_atoms": equity,
                "realized_pnl_atoms": realized,
                "unrealized_pnl_atoms": unrealized,
                "remaining_lots": lots,
                "position_value_atoms_at_last_mark": equity - cash,
                "terminal_liquidation_performed": False,
                "quote_scale": cfg["quote_scale"],
            }
        )
    return rows


def invoke(binary, envelope, path):
    study.publish(path, envelope)
    result = subprocess.run(
        [str(binary), "paper-continuous-research", "--input", str(path)],
        cwd=path.parent,
        env={},
        capture_output=True,
        timeout=180,
        check=False,
    )
    require(result.returncode == 0, "continuous_research_refused")
    require(0 < len(result.stdout) <= MAX_REPORT, "continuous_report_size")
    return json.loads(result.stdout, object_pairs_hook=archive.unique_object), result.stdout


def run(binary, output, *, downloader=history.download_day, runner=invoke):
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_binary")
    pinned = suite.executable_digest(binary)
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    output.mkdir(mode=0o700)
    receipts = output / "receipts"
    receipts.mkdir(mode=0o700)
    cfg = consensus.template()
    template_sha = study.publish(output / "template.json", cfg)
    plan_sha = study.publish(
        output / "experiment.json",
        {
            "version": 1,
            **consensus.SAFETY,
            "mode": MODE,
            "development_start": consensus.START.isoformat(),
            "development_days": consensus.DEV_DAYS,
            "evaluation_bars": consensus.FOLDS * consensus.TEST,
            "previously_observed_data": True,
            "selection_performed": False,
            "cost_profiles": consensus.COSTS,
            "template_sha256": template_sha,
            "binary_sha256": pinned,
        },
    )
    history.sync_directory(output)
    with tempfile.TemporaryDirectory(prefix="continuous-paper-study-") as tmp:
        root = Path(tmp)
        raw = root / "raw"
        raw.mkdir(mode=0o700)
        days = [
            study.collect_day(
                consensus.START + timedelta(days=i), raw, receipts, downloader=downloader
            )
            for i in range(consensus.DEV_DAYS)
        ]
        development, manifest_sha = study.export_envelope(
            output, raw, days, "development", start=consensus.START, template=cfg
        )
        profiles = {}
        for name in consensus.COSTS:
            require(suite.executable_digest(binary) == pinned, "research_binary_changed")
            envelope = continuous_input(development, name)
            report, content = runner(binary, envelope, root / f"{name}-input.json")
            rows = summarize(report, envelope)
            history.write_new(output / f"{name}-continuous.json", content)
            profiles[name] = {
                "report_sha256": history.sha256(content),
                "results": rows,
            }
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        result = {
            "version": 1,
            **consensus.SAFETY,
            "mode": MODE,
            "plan_sha256": plan_sha,
            "development_manifest_sha256": manifest_sha,
            "development_bars": consensus.DEV_BARS,
            "evaluation_bars": consensus.FOLDS * consensus.TEST,
            "previously_observed_data": True,
            "reserved_data_requested": False,
            "selection_performed": False,
            "separate_accounts_not_portfolio": True,
            "cash_reference_return_bps": 0,
            "profiles": profiles,
        }
        study.publish(output / "result.json", result)
        history.sync_directory(receipts)
        history.sync_directory(output)
        history.sync_directory(output.parent)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(archive.canonical(run(args.binary, args.output)))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        parser.exit(2, "Continuous paper research refused; preserve retained evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
