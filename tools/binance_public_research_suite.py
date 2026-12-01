"""Fixed three-window public historical paper research, never order execution."""

import argparse
import hashlib
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive
from tools import binance_public_research_trial as study
from tools import paper_research_review as gate

MAX_BINARY_BYTES = 128 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise archive.ArchiveError(reason)


def executable_digest(binary):
    total = 0
    digest = hashlib.sha256()
    with binary.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            total += len(block)
            require(total <= MAX_BINARY_BYTES, "research_binary_size")
            digest.update(block)
    require(total > 0, "research_binary_empty")
    return digest.hexdigest()


def suite(
    binary,
    output,
    policy_path,
    policy_sha256,
    *,
    study_runner=None,
    extended=False,
    cost_stress=False,
):
    """Pin all dates and assumptions before fetching, and score every window.

    Do not search over the dates or tune against the final holdout. The first
    window is already known from an earlier study; the two subsequent windows
    are fixed adjacent periods, not statistically independent markets.
    """
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_research_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    policy = gate.validate_policy(gate.read_pinned(policy_path, policy_sha256))
    require(
        policy["symbol"] == study.SYMBOL and policy["interval"] == study.INTERVAL,
        "study_policy_market_mismatch",
    )
    require(type(extended) is bool, "invalid_study_profile")
    starts = study.EXTENDED_STARTS if extended else study.STUDY_STARTS
    development_days = study.EXTENDED_DEVELOPMENT_DAYS if extended else study.DEVELOPMENT_DAYS
    holdout_days = study.EXTENDED_HOLDOUT_DAYS if extended else 1
    holdout_bars = holdout_days * 24
    runner = study_runner or study.trial
    template = study.research_template(cost_stress)
    cost_profile = "doubled_cost" if cost_stress else "baseline"
    template_sha = history.sha256(archive.canonical(template).encode("ascii"))
    binary_sha = executable_digest(binary)
    windows = [
        {
            "development_start": start.isoformat(),
            "development_days": development_days,
            "holdout_date": (start + timedelta(days=development_days)).isoformat(),
            **({"holdout_days": holdout_days} if extended else {}),
        }
        for start in starts
    ]
    plan = {
        "version": 1,
        "mode": (
            "fixed_extended_holdout_research_plan"
            if extended
            else "fixed_three_window_paper_research_plan"
        ),
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "symbol": study.SYMBOL,
        "interval": study.INTERVAL,
        "template_sha256": template_sha,
        "binary_sha256": binary_sha,
        "policy_file_sha256": policy_sha256,
        "policy": policy,
        "windows": windows,
        "train_bars": study.TRAIN_BARS,
        "holdout_bars": holdout_bars,
        "walk_forward_test_bars": study.TEST_BARS,
        "selection_min_train_fills": 1,
        "selection_max_train_drawdown_bps": 1000,
        "cost_profile": cost_profile,
        "fee_bps": template["execution"]["fee_bps"],
        "slippage_bps": template["execution"]["slippage_bps"],
        "market_context_method": study.PRICE_CONTEXT_METHOD,
        "market_context_used_for_selection": False,
    }
    output.mkdir(mode=0o700)
    plan_sha = study.publish(output / "suite-plan.json", plan)
    print(f"Fixed suite plan SHA-256: {plan_sha}", flush=True)
    summaries = []
    receipts = []
    for index, start in enumerate(starts):
        require(executable_digest(binary) == binary_sha, "research_binary_changed")
        directory = output / f"window-{index + 1}"
        options = {"extended": True} if extended else {}
        if cost_stress:
            options["cost_stress"] = True
        result = runner(binary, directory, start=start, **options)
        summary_path = directory / "summary.json"
        summary_sha = history.sha256(history.read_regular(summary_path, gate.MAX_FILE))
        retained = gate.read_pinned(summary_path, summary_sha)
        require(
            retained == result
            and retained["holdout_date"] == windows[index]["holdout_date"]
            and retained["development_days"] == development_days
            and retained.get("holdout_days", 1) == holdout_days
            and retained["holdout_bars"] == holdout_bars
            and retained["template_sha256"] == template_sha
            and retained.get("cost_profile", "baseline") == cost_profile,
            "research_window_or_assumptions_changed",
        )
        summaries.append(retained)
        receipts.append(
            {
                **windows[index],
                "summary_sha256": summary_sha,
                "development_manifest_sha256": retained["development_manifest_sha256"],
                "full_manifest_sha256": retained["full_manifest_sha256"],
                "plan_file_sha256": retained["plan_file_sha256"],
                "development_research_sha256": retained["development_research_sha256"],
                "holdout_evaluation_sha256": retained["holdout_evaluation_sha256"],
                "development": retained["development"],
                "holdout": retained["holdout"],
                "market_context": retained.get("market_context"),
            }
        )
    require(executable_digest(binary) == binary_sha, "research_binary_changed")
    require(gate.read_pinned(policy_path, policy_sha256) == policy, "research_policy_changed")
    reviewed = gate.review(policy, summaries)
    result = {
        "version": 1,
        "mode": (
            "fixed_extended_holdout_public_paper_research"
            if extended
            else "fixed_three_window_public_paper_research"
        ),
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "automatic_strategy_promotion": False,
        "statistical_independence_proven": False,
        "market_context_used_for_selection": False,
        "cost_profile": cost_profile,
        "fee_bps": template["execution"]["fee_bps"],
        "slippage_bps": template["execution"]["slippage_bps"],
        "historical_market_rules_verified": False,
        "suite_plan_sha256": plan_sha,
        "template_sha256": template_sha,
        "binary_sha256": binary_sha,
        "policy_file_sha256": policy_sha256,
        "total_bars": sum(item["total_bars"] for item in summaries),
        "windows": receipts,
        "review": reviewed,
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
    parser.add_argument("--extended-holdout", action="store_true")
    parser.add_argument("--cost-stress", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = suite(
            args.binary,
            args.output,
            args.policy,
            args.expected_policy_sha256,
            extended=args.extended_holdout,
            cost_stress=args.cost_stress,
        )
        print(archive.canonical(result))
        # A negative scientific finding is still a successfully completed study.
        return 0
    except KeyboardInterrupt:
        return 130
    except archive.ArchiveError as error:
        # Only expose fixed, identifier-shaped refusal codes, not URLs or payloads.
        reason = str(error.reason)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
            reason = "unspecified_archive_refusal"
        parser.exit(2, f"Public research suite refused ({reason}); preserve partial evidence.\n")
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Public research suite refused; preserve partial evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
