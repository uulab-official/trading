"""Compare digest-pinned baseline and doubled-cost paper research suites.

This is an offline diagnostic, not an execution or promotion gate.
"""

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive
from tools import paper_research_review as gate

MODES = {
    "fixed_three_window_public_paper_research",
    "fixed_extended_holdout_public_paper_research",
}


def require(condition, reason):
    gate.require(condition, reason)


def day(value):
    result = date.fromisoformat(value)
    require(result.isoformat() == value, "noncanonical_window_date")
    return result


def validate(suite, profile):
    require(
        type(suite["version"]) is int
        and suite["version"] == 1
        and suite["mode"] in MODES
        and suite["cost_profile"] == profile,
        "wrong_suite_profile",
    )
    for field in (
        "live_orders_enabled",
        "safe_to_submit",
        "operational_approval",
        "automatic_strategy_promotion",
        "statistical_independence_proven",
        "market_context_used_for_selection",
        "historical_market_rules_verified",
    ):
        require(suite[field] is False, "unsafe_suite_flag")
    for field in (
        "suite_plan_sha256",
        "template_sha256",
        "binary_sha256",
        "policy_file_sha256",
    ):
        gate.digest(suite[field])
    gate.integer(suite["fee_bps"], 1, 10_000)
    gate.integer(suite["slippage_bps"], 1, 10_000)
    review = suite["review"]
    require(
        review["mode"] == "historical_paper_research_review"
        and type(review["version"]) is int
        and review["version"] == 1
        and review["decision"] in ("blocked", "candidate_for_further_review"),
        "wrong_review_mode",
    )
    for field in (
        "live_orders_enabled",
        "safe_to_submit",
        "operational_approval",
        "automatic_strategy_promotion",
        "source_authentication_verified",
    ):
        require(review[field] is False, "unsafe_review_flag")
    policy = gate.validate_policy(review["policy"])
    windows = suite["windows"]
    require(
        isinstance(windows, list)
        and len(windows) == 3
        and gate.integer(review["studies"], 1, 3) == len(windows)
        and len(review["findings"]) == len(windows),
        "invalid_window_count",
    )
    step = archive.INTERVALS[policy["interval"]]
    expected_days = 7 if suite["mode"] == "fixed_extended_holdout_public_paper_research" else 1
    previous_end = None
    total_bars = 0
    studies = []
    for window in windows:
        start = day(window["development_start"])
        holdout = day(window["holdout_date"])
        days = gate.integer(window["development_days"], 1, 366)
        holdout_days = gate.integer(window.get("holdout_days", 1), 1, 7)
        require(
            holdout_days == expected_days
            and start + timedelta(days=days) == holdout
            and (previous_end is None or start >= previous_end),
            "invalid_window_geometry",
        )
        previous_end = holdout + timedelta(days=holdout_days)
        require(86_400_000 % step == 0, "unsupported_window_interval")
        development_bars = days * (86_400_000 // step)
        bars = holdout_days * (86_400_000 // step)
        gate.integer(bars, 2, 240)
        total_bars += development_bars + bars
        gate.digest(window["summary_sha256"])
        # Rebuild the same review input from the published window receipts.
        # This checks internal consistency, not the authenticity of raw market data.
        studies.append(
            {
                **window,
                "mode": "fixed_public_history_paper_study",
                "version": 1,
                "symbol": policy["symbol"],
                "interval": policy["interval"],
                "development_bars": development_bars,
                "holdout_bars": bars,
                "holdout_days": holdout_days,
                "total_bars": development_bars + bars,
                "template_sha256": suite["template_sha256"],
                "live_orders_enabled": False,
                "safe_to_submit": False,
                "actual_account_verified": False,
                "real_operation_uptime_proven": False,
                "historical_data_only": True,
                "modeled_costs_not_broker_fills": True,
                "market_rules_historically_verified": False,
            }
        )
    require(
        gate.integer(suite["total_bars"], 1, 10**9) == total_bars,
        "total_bar_count_mismatch",
    )
    calculated = gate.review(policy, studies)
    require(calculated == review, "suite_review_mismatch")
    return calculated["findings"]


def read_retained_suite(path, expected, profile):
    """Check the pinned suite, its saved plan and every retained window summary."""
    path = Path(path)
    suite = gate.read_pinned(path, expected)
    validate(suite, profile)
    root = path.parent
    plan = gate.read_pinned(root / "suite-plan.json", suite["suite_plan_sha256"])
    plan_mode = (
        "fixed_extended_holdout_research_plan"
        if suite["mode"] == "fixed_extended_holdout_public_paper_research"
        else "fixed_three_window_paper_research_plan"
    )
    require(
        type(plan["version"]) is int
        and plan["version"] == 1
        and plan["mode"] == plan_mode
        and plan["live_orders_enabled"] is False
        and plan["safe_to_submit"] is False
        and plan["market_context_used_for_selection"] is False,
        "invalid_retained_plan",
    )
    for field in (
        "binary_sha256",
        "template_sha256",
        "policy_file_sha256",
        "cost_profile",
        "fee_bps",
        "slippage_bps",
    ):
        require(plan[field] == suite[field], "retained_plan_assumptions_mismatch")
    policy = suite["review"]["policy"]
    require(
        plan["policy"] == policy
        and plan["symbol"] == policy["symbol"]
        and plan["interval"] == policy["interval"],
        "retained_plan_policy_mismatch",
    )
    windows = suite["windows"]
    require(
        isinstance(plan["windows"], list) and len(plan["windows"]) == len(windows),
        "retained_plan_window_count",
    )
    summaries = []
    for index, (window, planned) in enumerate(zip(windows, plan["windows"]), 1):
        for field in ("development_start", "development_days", "holdout_date"):
            require(window[field] == planned[field], "retained_plan_window_mismatch")
        require(
            window.get("holdout_days", 1) == planned.get("holdout_days", 1),
            "retained_plan_window_mismatch",
        )
        directory = root / f"window-{index}"
        require(directory.is_dir() and not directory.is_symlink(), "unsafe_window_directory")
        summary = gate.read_pinned(directory / "summary.json", window["summary_sha256"])
        for field in (
            "development_days",
            "holdout_date",
            "development",
            "holdout",
            *gate.STUDY_DIGESTS[1:],
        ):
            require(summary[field] == window[field], "retained_window_receipt_mismatch")
        require(
            summary.get("holdout_days", 1) == window.get("holdout_days", 1)
            and summary["holdout_bars"] == plan["holdout_bars"]
            and summary["template_sha256"] == suite["template_sha256"]
            and summary.get("cost_profile", "baseline") == profile
            and summary.get("market_context") == window.get("market_context"),
            "retained_window_assumptions_mismatch",
        )
        summaries.append(summary)
    require(
        sum(item["total_bars"] for item in summaries) == suite["total_bars"]
        and gate.review(policy, summaries) == suite["review"],
        "retained_suite_review_mismatch",
    )
    return suite


def compare(baseline, stress):
    left = validate(baseline, "baseline")
    right = validate(stress, "doubled_cost")
    for field in ("mode", "binary_sha256", "policy_file_sha256", "total_bars"):
        require(baseline[field] == stress[field], "unmatched_suite_assumptions")
    require(
        baseline["review"]["policy"] == stress["review"]["policy"]
        and baseline["template_sha256"] != stress["template_sha256"]
        and baseline["suite_plan_sha256"] != stress["suite_plan_sha256"]
        and stress["fee_bps"] == 2 * baseline["fee_bps"]
        and stress["slippage_bps"] == 2 * baseline["slippage_bps"],
        "invalid_cost_pair",
    )
    pairs = []
    for a, b, x, y in zip(baseline["windows"], stress["windows"], left, right):
        for field in (
            "development_start",
            "development_days",
            "holdout_date",
            "development_manifest_sha256",
            "full_manifest_sha256",
        ):
            require(a[field] == b[field], "unmatched_historical_window")
        require(
            a.get("holdout_days", 1) == b.get("holdout_days", 1),
            "unmatched_holdout_duration",
        )
        first, second = x["holdout"], y["holdout"]
        comparable = first is not None and second is not None
        same = comparable and x["strategy"] == y["strategy"]
        pairs.append(
            {
                "holdout_date": x["holdout_date"],
                "baseline_strategy": x["strategy"],
                "stress_strategy": y["strategy"],
                "same_candidate": same,
                "baseline": first,
                "stress": second,
                "pipeline_return_delta_bps": (
                    second["return_bps"] - first["return_bps"] if comparable else None
                ),
                "baseline_reasons": x["reasons"],
                "stress_reasons": y["reasons"],
            }
        )
    reasons = []
    if baseline["review"]["decision"] != "candidate_for_further_review":
        reasons.append("baseline_review_blocked")
    if stress["review"]["decision"] != "candidate_for_further_review":
        reasons.append("stress_review_blocked")
    if not all(pair["same_candidate"] for pair in pairs):
        reasons.append("candidate_changed_or_missing")
    if any(
        pair["stress"] is None
        or pair["stress"]["fills"] == 0
        or pair["stress"]["return_bps"] <= 0
        or pair["stress"]["buys_halted"]
        for pair in pairs
    ):
        reasons.append("stress_holdout_not_positive_and_active")
    return {
        "version": 1,
        "mode": "offline_matched_paper_cost_comparison",
        "decision": "blocked" if reasons else "diagnostic_only_further_review",
        "reasons": reasons,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "automatic_strategy_promotion": False,
        "source_authentication_verified": False,
        "causal_cost_effect_proven": False,
        "statistical_independence_proven": False,
        "compounded_return_computed": False,
        "baseline_cost_bps": {
            "fee": baseline["fee_bps"],
            "slippage": baseline["slippage_bps"],
        },
        "stress_cost_bps": {
            "fee": stress["fee_bps"],
            "slippage": stress["slippage_bps"],
        },
        "windows": pairs,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "stress"):
        parser.add_argument(f"--{name}", required=True, type=Path)
        parser.add_argument(f"--expected-{name}-sha256", required=True)
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="diagnose summaries without checking retained plan and window files",
    )
    args = parser.parse_args(argv)
    try:
        if args.summary_only:
            baseline = gate.read_pinned(args.baseline, args.expected_baseline_sha256)
            stress = gate.read_pinned(args.stress, args.expected_stress_sha256)
        else:
            baseline = read_retained_suite(args.baseline, args.expected_baseline_sha256, "baseline")
            stress = read_retained_suite(args.stress, args.expected_stress_sha256, "doubled_cost")
        report = compare(baseline, stress)
        report["retained_plan_and_window_files_verified"] = not args.summary_only
        report["baseline_sha256"] = args.expected_baseline_sha256
        report["stress_sha256"] = args.expected_stress_sha256
        print(archive.canonical(report))
        return 2 if report["decision"] == "blocked" else 0
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError):
        print("Cost comparison refused; no strategy approved.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
