"""Fail-closed research review gate for pinned historical paper study summaries.

This never selects live orders, changes a strategy or approves operation.
Even a passing research screen is only a candidate for independent review.
"""

import argparse
import hashlib
import json
import re
import stat
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_public_archive as archive

DIGEST = re.compile(r"[a-f0-9]{64}\Z")
STRATEGY = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
MAX_FILE = 128 * 1024
MAX_STUDIES = 32
POLICY_FIELDS = {
    "version",
    "symbol",
    "interval",
    "min_studies",
    "min_evaluated_folds_per_study",
    "min_positive_fold_ratio_bps",
    "min_mean_test_return_bps",
    "max_test_drawdown_bps",
    "min_holdout_fills",
    "min_holdout_return_bps",
    "max_holdout_drawdown_bps",
}
STUDY_DIGESTS = (
    "template_sha256",
    "development_manifest_sha256",
    "full_manifest_sha256",
    "plan_file_sha256",
    "development_research_sha256",
    "holdout_evaluation_sha256",
)


def require(condition, reason):
    if not condition:
        raise archive.ArchiveError(reason)


def integer(value, minimum, maximum):
    require(type(value) is int and minimum <= value <= maximum, "invalid_review_integer")
    return value


def digest(value):
    require(isinstance(value, str) and DIGEST.fullmatch(value), "invalid_review_digest")
    return value


def read_pinned(path, expected):
    path = Path(path)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_review_file")
    with path.open("rb") as handle:
        raw = handle.read(MAX_FILE + 1)
    require(0 < len(raw) <= MAX_FILE, "review_file_size")
    require(hashlib.sha256(raw).hexdigest() == digest(expected), "review_digest_mismatch")
    data = json.loads(raw, object_pairs_hook=archive.unique_object)
    require(isinstance(data, dict), "invalid_review_object")
    return data


def validate_policy(policy):
    require(isinstance(policy, dict) and set(policy) == POLICY_FIELDS, "invalid_review_policy")
    require(type(policy["version"]) is int and policy["version"] == 1, "invalid_policy_version")
    require(archive.SYMBOL.fullmatch(policy["symbol"]), "invalid_policy_symbol")
    require(policy["interval"] in archive.INTERVALS, "invalid_policy_interval")
    integer(policy["min_studies"], 1, MAX_STUDIES)
    integer(policy["min_evaluated_folds_per_study"], 1, 256)
    integer(policy["min_positive_fold_ratio_bps"], 1, 10_000)
    integer(policy["min_mean_test_return_bps"], 1, 10_000)
    integer(policy["max_test_drawdown_bps"], 0, 10_000)
    integer(policy["min_holdout_fills"], 1, 240)
    integer(policy["min_holdout_return_bps"], 1, 10_000)
    integer(policy["max_holdout_drawdown_bps"], 0, 10_000)
    return policy


def study_range(study, policy):
    require(study.get("mode") == "fixed_public_history_paper_study", "wrong_study_mode")
    require(type(study.get("version")) is int and study["version"] == 1, "wrong_study_version")
    for field in (
        "live_orders_enabled",
        "safe_to_submit",
        "actual_account_verified",
        "real_operation_uptime_proven",
    ):
        require(study[field] is False, "invalid_study_safety_flag")
    for field in ("historical_data_only", "modeled_costs_not_broker_fills"):
        require(study[field] is True, "invalid_study_method")
    require(type(study["market_rules_historically_verified"]) is bool, "invalid_study_method")
    require(
        study["symbol"] == policy["symbol"] and study["interval"] == policy["interval"],
        "study_market_mismatch",
    )
    for field in STUDY_DIGESTS:
        digest(study[field])
    duration = integer(study["development_days"], 1, 366)
    bars = integer(study["development_bars"], 2, archive.MAX_RESEARCH_BARS)
    holdout = integer(study["holdout_bars"], 2, 240)
    holdout_days = integer(study.get("holdout_days", 1), 1, 7)
    step = archive.INTERVALS[policy["interval"]]
    require(
        bars * step == duration * 86_400_000
        and holdout * step == holdout_days * 86_400_000
        and study["total_bars"] == bars + holdout
        and bars + holdout <= archive.MAX_RESEARCH_BARS,
        "study_window_mismatch",
    )
    first_holdout = date.fromisoformat(study["holdout_date"])
    require(first_holdout.isoformat() == study["holdout_date"], "noncanonical_study_date")
    return (
        first_holdout - timedelta(days=duration),
        first_holdout + timedelta(days=holdout_days - 1),
    )


def evaluate_study(study, policy):
    development = study["development"]
    evaluated = integer(development["evaluated_folds"], 0, 256)
    skipped = integer(development["skipped_folds"], 0, 256)
    positive = integer(development["positive_test_folds"], 0, evaluated)
    require(1 <= evaluated + skipped <= 256, "invalid_study_fold_count")
    mean = development["mean_test_return_bps"]
    drawdown = development["worst_test_drawdown_bps"]
    if evaluated == 0:
        require(mean is None and drawdown is None, "fabricated_unscored_return")
    else:
        integer(mean, -10_000, 10**24)
        integer(drawdown, 0, 10_000)
    reasons = []
    if evaluated < policy["min_evaluated_folds_per_study"]:
        reasons.append("insufficient_evaluated_folds")
    if skipped:
        reasons.append("unscored_folds_present")
    if evaluated == 0 or positive * 10_000 < evaluated * policy["min_positive_fold_ratio_bps"]:
        reasons.append("insufficient_positive_fold_ratio")
    if mean is None or mean < policy["min_mean_test_return_bps"]:
        reasons.append("mean_return_below_threshold")
    if drawdown is None or drawdown > policy["max_test_drawdown_bps"]:
        reasons.append("test_drawdown_unverified_or_excessive")
    result = study["holdout"]
    selected = None
    holdout_metrics = None
    if result is None:
        reasons.append("no_eligible_holdout_strategy")
    else:
        require(isinstance(result, dict), "invalid_holdout_result")
        selected = result["strategy"]
        require(isinstance(selected, str) and STRATEGY.fullmatch(selected), "invalid_strategy")
        fills = integer(result["fills"], 0, study["holdout_bars"])
        ret = integer(result["return_bps"], -10_000, 10**24)
        dd = integer(result["max_sampled_drawdown_bps"], 0, 10_000)
        fees = integer(result["fees_atoms"], 0, (1 << 64) - 1)
        scale = integer(result["quote_scale"], 0, 18)
        require(type(result["buys_halted"]) is bool, "invalid_holdout_risk_flag")
        # A final holdout starts with fresh cash and no holdings. A nonzero
        # return, fees or sampled drawdown without any fills is inconsistent.
        require(fills != 0 or (ret == dd == fees == 0), "inconsistent_zero_fill_holdout")
        holdout_metrics = {
            "fills": fills,
            "return_bps": ret,
            "max_sampled_drawdown_bps": dd,
            "fees_atoms": fees,
            "quote_scale": scale,
            "buys_halted": result["buys_halted"],
        }
        if fills < policy["min_holdout_fills"]:
            reasons.append("insufficient_holdout_fills")
        if ret < policy["min_holdout_return_bps"]:
            reasons.append("holdout_return_below_threshold")
        if dd > policy["max_holdout_drawdown_bps"]:
            reasons.append("holdout_drawdown_excessive")
        if result["buys_halted"]:
            reasons.append("holdout_risk_halt")
    return {
        "holdout_date": study["holdout_date"],
        "strategy": selected,
        "development": {
            "evaluated_folds": evaluated,
            "skipped_folds": skipped,
            "positive_test_folds": positive,
            "mean_test_return_bps": mean,
            "worst_test_drawdown_bps": drawdown,
        },
        "holdout": holdout_metrics,
        "reasons": reasons,
    }


def descriptive_metrics(findings):
    """Counts and ranges only, never a compounded multi-window return."""
    development = [item["development"] for item in findings]
    holdouts = [item["holdout"] for item in findings if item["holdout"] is not None]
    returns = [item["return_bps"] for item in holdouts]
    return {
        "development": {
            "evaluated_folds": sum(item["evaluated_folds"] for item in development),
            "skipped_folds": sum(item["skipped_folds"] for item in development),
            "positive_test_folds": sum(item["positive_test_folds"] for item in development),
        },
        "holdout": {
            "evaluated_windows": len(holdouts),
            "missing_windows": len(findings) - len(holdouts),
            "windows_with_fills": sum(item["fills"] > 0 for item in holdouts),
            "total_simulated_fills": sum(item["fills"] for item in holdouts),
            "positive_return_windows": sum(value > 0 for value in returns),
            "negative_return_windows": sum(value < 0 for value in returns),
            "flat_return_windows": sum(value == 0 for value in returns),
            "worst_return_bps": min(returns, default=None),
            "best_return_bps": max(returns, default=None),
        },
        "compounded_return_computed": False,
        "statistical_independence_proven": False,
    }


def review(policy, studies):
    """Studies are already digest-checked; reject duplicated or overlapping ranges."""
    validate_policy(policy)
    require(isinstance(studies, list) and 1 <= len(studies) <= MAX_STUDIES, "invalid_study_count")
    ordered = sorted(
        ((study_range(study, policy), study) for study in studies),
        key=lambda item: item[0],
    )
    previous = None
    templates = set()
    durations = set()
    plans = set()
    findings = []
    for (start, end), study in ordered:
        require(previous is None or start > previous, "overlapping_study_ranges")
        previous = end
        require(study["plan_file_sha256"] not in plans, "duplicate_study_plan")
        plans.add(study["plan_file_sha256"])
        templates.add(study["template_sha256"])
        durations.add((study["development_days"], study.get("holdout_days", 1)))
        findings.append(evaluate_study(study, policy))
    reasons = []
    if len(studies) < policy["min_studies"]:
        reasons.append("insufficient_independent_study_windows")
    if len(templates) != 1 or len(durations) != 1:
        reasons.append("different_research_assumptions")
    candidates = {item["strategy"] for item in findings}
    if len(candidates) != 1 or None in candidates:
        reasons.append("no_consistent_frozen_candidate")
    if any(item["reasons"] for item in findings):
        reasons.append("study_thresholds_not_met")
    # Never authorize operation. Summary files cannot establish authenticity,
    # historical filters, actual fills, true uptime or independent review.
    return {
        "version": 1,
        "mode": "historical_paper_research_review",
        "decision": "blocked" if reasons else "candidate_for_further_review",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "operational_approval": False,
        "automatic_strategy_promotion": False,
        "source_authentication_verified": False,
        "studies": len(studies),
        "policy": policy,
        "reasons": reasons,
        "findings": findings,
        "descriptive_metrics": descriptive_metrics(findings),
        "production_blockers": [
            "independent_research_and_historical_rule_review_required",
            "actual_market_operation_and_profitability_unproven",
            "broker_authentication_and_reconciliation_unverified",
            "explicit_operator_approval_required",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--expected-policy-sha256", required=True)
    parser.add_argument("--study", required=True, type=Path, action="append")
    parser.add_argument("--expected-study-sha256", required=True, action="append")
    args = parser.parse_args(argv)
    try:
        require(len(args.study) == len(args.expected_study_sha256), "study_digest_count_mismatch")
        policy = read_pinned(args.policy, args.expected_policy_sha256)
        studies = [
            read_pinned(path, expected)
            for path, expected in zip(args.study, args.expected_study_sha256)
        ]
        result = review(policy, studies)
        result["policy_file_sha256"] = args.expected_policy_sha256
        result["study_file_sha256"] = args.expected_study_sha256
        print(archive.canonical(result))
        return 2 if result["decision"] == "blocked" else 0
    except (ValueError, OSError, KeyError, TypeError, AttributeError, OverflowError):
        print("Research evidence refused; no strategy approved.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
