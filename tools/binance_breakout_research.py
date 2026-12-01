"""One fixed later public-data hypothesis screen; no orders or strategy promotion."""

import argparse
import copy
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive
from tools import binance_public_research_suite as suite
from tools import binance_public_research_trial as study
from tools import paper_research_review as gate

START = date(2025, 4, 24)
DEVELOPMENT_DAYS = 21
HOLDOUT_DAYS = 7
HOLDOUT_BARS = HOLDOUT_DAYS * 24
FOLLOWUP_STARTS = tuple(START + timedelta(days=28 * i) for i in range(1, 4))


def template():
    candidate = copy.deepcopy(study.TEMPLATE)
    candidate["strategies"].append(
        {
            "id": "channel-20-10",
            "strategy": {"kind": "donchian_breakout", "entry_period": 20, "exit_period": 10},
        }
    )
    return candidate


def run(
    binary,
    output,
    policy_path,
    policy_sha256,
    *,
    downloader=history.download_day,
    start=START,
):
    study.require(start in (START, *FOLLOWUP_STARTS), "unsupported_channel_window")
    binary = Path(binary).resolve(strict=True)
    study.require(binary.is_file() and os.access(binary, os.X_OK), "invalid_research_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    study.require(not os.path.lexists(output), "research_output_exists")
    policy = gate.validate_policy(gate.read_pinned(policy_path, policy_sha256))
    study.require(
        policy["symbol"] == study.SYMBOL and policy["interval"] == study.INTERVAL,
        "study_policy_market_mismatch",
    )
    binary_sha = suite.executable_digest(binary)
    candidate = template()
    holdout_day = start + timedelta(days=DEVELOPMENT_DAYS)
    output.mkdir(mode=0o700)
    receipts = output / "receipts"
    receipts.mkdir(mode=0o700)
    template_sha = study.publish(output / "template.json", candidate)
    study.publish(
        output / "experiment.json",
        {
            "mode": "exploratory_channel_paper_hypothesis",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "template_sha256": template_sha,
            "binary_sha256": binary_sha,
            "policy_file_sha256": policy_sha256,
            "development_start": start.isoformat(),
            "development_days": DEVELOPMENT_DAYS,
            "holdout_date": holdout_day.isoformat(),
            "holdout_days": HOLDOUT_DAYS,
            "train_bars": study.TRAIN_BARS,
            "walk_forward_test_bars": study.TEST_BARS,
            "min_train_fills": 1,
            "max_train_drawdown_bps": 1000,
        },
    )
    history.sync_directory(output)

    def invoke(command, args, directory):
        study.require(suite.executable_digest(binary) == binary_sha, "research_binary_changed")
        return study.run_research(binary, command, args, directory)

    def envelope(raw, days, name):
        manifest = output / f"{name}-manifest.json"
        sha = study.publish(
            manifest,
            {"version": 1, "symbol": study.SYMBOL, "interval": study.INTERVAL, "days": days},
        )
        data = history.export_research(
            manifest,
            sha,
            raw,
            candidate,
            start_open_ms=history.midnight(start),
            count=len(days) * 24,
        )
        return data, sha

    with tempfile.TemporaryDirectory(prefix="channel-paper-research-") as temporary:
        root = Path(temporary)
        raw = root / "raw"
        raw.mkdir(mode=0o700)
        days = [
            study.collect_day(start + timedelta(days=i), raw, receipts, downloader=downloader)
            for i in range(DEVELOPMENT_DAYS)
        ]
        development, development_sha = envelope(raw, days, "development")
        dev_path = root / "development.json"
        study.publish(dev_path, development)
        selection = [
            "--train-bars",
            str(study.TRAIN_BARS),
            "--min-train-fills",
            "1",
            "--max-train-drawdown-bps",
            "1000",
        ]
        plan, plan_bytes = invoke(
            "paper-holdout-plan",
            ["--input", str(dev_path), "--holdout-bars", str(HOLDOUT_BARS), *selection],
            root,
        )
        study.require(
            plan["mode"] == "offline_paper_holdout_plan"
            and plan["source"] == history.SOURCE
            and plan["development_bar_count"] == DEVELOPMENT_DAYS * 24
            and plan["holdout_start_ms"] == history.midnight(holdout_day)
            and plan["holdout_end_ms"]
            == history.midnight(holdout_day + timedelta(days=HOLDOUT_DAYS)) - 1
            and [row["id"] for row in plan["training_candidates"]]
            == [row["id"] for row in candidate["strategies"]],
            "unexpected_channel_plan",
        )
        plan_path = output / "holdout-plan.json"
        history.write_new(plan_path, plan_bytes)
        plan_sha = history.sha256(plan_bytes)
        history.sync_directory(output)
        print(f"Frozen exploratory plan SHA-256: {plan_sha}", flush=True)
        walk, _ = invoke(
            "paper-walk-forward",
            [
                "--input",
                str(dev_path),
                "--archive-input",
                "--test-bars",
                str(study.TEST_BARS),
                *selection,
            ],
            root,
        )
        study.require(
            walk["mode"] == "offline_paper_archive_research"
            and walk["source"] == history.SOURCE
            and walk["input_bar_count"] == DEVELOPMENT_DAYS * 24,
            "unexpected_channel_development",
        )
        for i in range(HOLDOUT_DAYS):
            days.append(
                study.collect_day(
                    holdout_day + timedelta(days=i),
                    raw,
                    receipts,
                    downloader=downloader,
                    cross_check=True,
                )
            )
        full, full_sha = envelope(raw, days, "full")
        full_path = root / "full.json"
        study.publish(full_path, full)
        holdout, _ = invoke(
            "paper-holdout-evaluate",
            [
                "--input",
                str(full_path),
                "--plan",
                str(plan_path),
                "--expected-plan-sha256",
                plan_sha,
            ],
            root,
        )
        study.require(
            holdout["mode"] == "offline_paper_final_holdout"
            and holdout["selected_strategy"] == plan["selected_strategy"]
            and holdout["holdout_start_ms"] == plan["holdout_start_ms"]
            and holdout["holdout_end_ms"] == plan["holdout_end_ms"],
            "unexpected_channel_holdout",
        )
        evaluated = holdout["holdout_result"]
        research = walk["research"]
        summary = {
            "version": 1,
            "mode": "fixed_public_history_paper_study",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "actual_account_verified": False,
            "real_operation_uptime_proven": False,
            "market_rules_historically_verified": False,
            "modeled_costs_not_broker_fills": True,
            "historical_data_only": True,
            "symbol": study.SYMBOL,
            "interval": study.INTERVAL,
            "development_days": DEVELOPMENT_DAYS,
            "development_bars": DEVELOPMENT_DAYS * 24,
            "holdout_date": holdout_day.isoformat(),
            "holdout_days": HOLDOUT_DAYS,
            "holdout_bars": HOLDOUT_BARS,
            "total_bars": len(days) * 24,
            "template_sha256": template_sha,
            "development_manifest_sha256": development_sha,
            "full_manifest_sha256": full_sha,
            "plan_file_sha256": plan_sha,
            "development_research_sha256": walk["research_sha256"],
            "holdout_evaluation_sha256": holdout["evaluation_sha256"],
            "development": {
                key: research[key]
                for key in (
                    "evaluated_folds",
                    "skipped_folds",
                    "positive_test_folds",
                    "mean_test_return_bps",
                    "worst_test_drawdown_bps",
                )
            },
            "holdout": (
                None
                if evaluated is None
                else {
                    "strategy": evaluated["id"],
                    "return_bps": evaluated["return_bps"],
                    "max_sampled_drawdown_bps": evaluated["max_sampled_drawdown_bps"],
                    "fills": evaluated["fills"],
                    "fees_atoms": evaluated["fees_atoms"],
                    "quote_scale": candidate["quote_scale"],
                    "buys_halted": evaluated["buys_halted"],
                }
            ),
        }
        study.require(suite.executable_digest(binary) == binary_sha, "research_binary_changed")
        study.require(
            gate.read_pinned(policy_path, policy_sha256) == policy, "research_policy_changed"
        )
        study.publish(output / "summary.json", summary)
        review = gate.review(policy, [summary])
        result = {
            "mode": "exploratory_channel_paper_result",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "operational_approval": False,
            "training_candidates": plan["training_candidates"],
            "summary": summary,
            "review": review,
        }
        study.publish(output / "result.json", result)
        history.sync_directory(receipts)
        history.sync_directory(output)
        history.sync_directory(output.parent)
        return result


def run_followup(binary, output, policy_path, policy_sha256, *, study_runner=None):
    """All fixed later windows must complete; never promote a historical candidate."""
    binary = Path(binary).resolve(strict=True)
    study.require(binary.is_file() and os.access(binary, os.X_OK), "invalid_research_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    study.require(not os.path.lexists(output), "research_output_exists")
    policy = gate.validate_policy(gate.read_pinned(policy_path, policy_sha256))
    study.require(
        policy["symbol"] == study.SYMBOL and policy["interval"] == study.INTERVAL,
        "study_policy_market_mismatch",
    )
    binary_sha = suite.executable_digest(binary)
    candidate = template()
    template_sha = history.sha256(archive.canonical(candidate).encode("ascii"))
    dates = [
        {
            "development_start": start.isoformat(),
            "holdout_date": (start + timedelta(days=DEVELOPMENT_DAYS)).isoformat(),
            "development_days": DEVELOPMENT_DAYS,
            "holdout_days": HOLDOUT_DAYS,
        }
        for start in FOLLOWUP_STARTS
    ]
    output.mkdir(mode=0o700)
    plan_sha = study.publish(
        output / "suite-plan.json",
        {
            "version": 1,
            "mode": "fixed_channel_followup_plan",
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "template_sha256": template_sha,
            "binary_sha256": binary_sha,
            "policy_file_sha256": policy_sha256,
            "policy": policy,
            "windows": dates,
            "train_bars": study.TRAIN_BARS,
            "walk_forward_test_bars": study.TEST_BARS,
            "min_train_fills": 1,
            "max_train_drawdown_bps": 1000,
        },
    )
    history.sync_directory(output)
    print(f"Frozen followup suite SHA-256: {plan_sha}", flush=True)
    runner = study_runner or run
    windows = []
    summaries = []
    for index, start in enumerate(FOLLOWUP_STARTS):
        study.require(suite.executable_digest(binary) == binary_sha, "research_binary_changed")
        directory = output / f"window-{index + 1}"
        result = runner(binary, directory, policy_path, policy_sha256, start=start)
        result_path = directory / "result.json"
        result_sha = history.sha256(history.read_regular(result_path, gate.MAX_FILE))
        retained = gate.read_pinned(result_path, result_sha)
        summary_path = directory / "summary.json"
        summary_sha = history.sha256(history.read_regular(summary_path, gate.MAX_FILE))
        summary = gate.read_pinned(summary_path, summary_sha)
        study.require(
            retained == result
            and retained["mode"] == "exploratory_channel_paper_result"
            and retained["live_orders_enabled"] is False
            and retained["safe_to_submit"] is False
            and retained["operational_approval"] is False
            and retained["summary"] == summary
            and summary["template_sha256"] == template_sha
            and summary["holdout_date"] == dates[index]["holdout_date"]
            and summary["development_days"] == DEVELOPMENT_DAYS
            and summary["holdout_days"] == HOLDOUT_DAYS
            and summary["total_bars"] == (DEVELOPMENT_DAYS + HOLDOUT_DAYS) * 24
            and [row["id"] for row in retained["training_candidates"]]
            == [row["id"] for row in candidate["strategies"]]
            and retained["review"] == gate.review(policy, [summary]),
            "channel_followup_evidence_mismatch",
        )
        summaries.append(summary)
        windows.append(
            {
                **dates[index],
                "result_sha256": result_sha,
                "summary_sha256": summary_sha,
                "training_candidates": retained["training_candidates"],
                "summary": summary,
            }
        )
    study.require(suite.executable_digest(binary) == binary_sha, "research_binary_changed")
    study.require(
        gate.read_pinned(policy_path, policy_sha256) == policy, "research_policy_changed"
    )
    result = {
        "version": 1,
        "mode": "fixed_channel_followup_result",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "automatic_strategy_promotion": False,
        "statistical_independence_proven": False,
        "suite_plan_sha256": plan_sha,
        "template_sha256": template_sha,
        "binary_sha256": binary_sha,
        "policy_file_sha256": policy_sha256,
        "total_bars": sum(summary["total_bars"] for summary in summaries),
        "windows": windows,
        "review": gate.review(policy, summaries),
    }
    study.publish(output / "suite-summary.json", result)
    history.sync_directory(output)
    history.sync_directory(output.parent)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--expected-policy-sha256", required=True)
    parser.add_argument("--three-window-followup", action="store_true")
    args = parser.parse_args(argv)
    try:
        runner = run_followup if args.three_window_followup else run
        result = runner(args.binary, args.output, args.policy, args.expected_policy_sha256)
        print(archive.canonical(result))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Exploratory channel study refused; preserve retained evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
