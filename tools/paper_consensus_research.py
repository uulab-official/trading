"""Fixed dual-cost public-history PAPER research, never a trading signal service."""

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

START = date(2025, 8, 14)
DEV_DAYS = 56
HOLDOUT_DAYS = 7
DEV_BARS = DEV_DAYS * 24
HOLDOUT_BARS = HOLDOUT_DAYS * 24
STEP = 3_600_000
WARMUP = 48
TRAIN = 144
TEST = 48
FOLDS = 24
COSTS = {"baseline": (10, 5), "stress": (20, 10)}
POLICY = {
    "min_active_folds": 16,
    "min_positive_folds": 13,
    "min_mean_bps_all_folds": 1,
    "max_drawdown_bps": 1000,
    "min_chronological_block_sum_bps": 0,
    "min_holdout_fills": 2,
}
CANDIDATES = [
    *copy.deepcopy(study.TEMPLATE["strategies"]),
    {"id": "ma-12-36", "strategy": {"kind": "ma_cross", "fast": 12, "slow": 36}},
    {
        "id": "rsi-21",
        "strategy": {"kind": "rsi", "period": 21, "oversold": 25, "overbought": 75},
    },
    {
        "id": "channel-20-10",
        "strategy": {"kind": "donchian_breakout", "entry_period": 20, "exit_period": 10},
    },
    {
        "id": "channel-48-24",
        "strategy": {"kind": "donchian_breakout", "entry_period": 48, "exit_period": 24},
    },
]
SAFETY = {
    "live_orders_enabled": False,
    "safe_to_submit": False,
    "operational_approval": False,
    "automatic_strategy_promotion": False,
    "profitability_proven": False,
    "statistical_independence_proven": False,
}


def require(condition, reason):
    study.require(condition, reason)


def integer(value, minimum=None, maximum=None):
    require(type(value) is int, "invalid_metric_type")
    require(minimum is None or value >= minimum, "metric_below_bound")
    require(maximum is None or value <= maximum, "metric_above_bound")
    return value


def template():
    cfg = copy.deepcopy(study.TEMPLATE)
    cfg.update(warmup_bars=WARMUP, strategies=copy.deepcopy(CANDIDATES))
    return cfg


def variant(envelope, candidate, profile):
    result = copy.deepcopy(envelope)
    cfg = result["scenario"]
    cfg["strategies"] = [copy.deepcopy(candidate)]
    fee, slip = COSTS[profile]
    cfg["execution"].update(fee_bps=fee, slippage_bps=slip)
    return result


def metrics(result, candidate):
    require(result["id"] == candidate, "wrong_result_candidate")
    initial = integer(result["initial_cash_atoms"], 1)
    require(initial == study.TEMPLATE["account"]["initial_cash"], "wrong_initial_cash")
    equity = integer(result["final_equity_atoms"], 0)
    difference = (equity - initial) * 10_000
    bps = (abs(difference) // initial) * (-1 if difference < 0 else 1)
    require(integer(result["return_bps"]) == bps, "inconsistent_return")
    fills = integer(result["fills"], 0)
    fees = integer(result["fees_atoms"], 0)
    dd = integer(result["max_sampled_drawdown_bps"], 0, 10_000)
    halted = result["buys_halted"]
    require(type(halted) is bool, "invalid_risk_flag")
    require(fills or (equity == initial and dd == 0 and fees == 0), "zero_fill_nonzero_result")
    return {
        "return_bps": bps,
        "positive_equity_change": equity > initial,
        "fills": fills,
        "fees_atoms": fees,
        "drawdown_bps": dd,
        "buys_halted": halted,
    }


def assess(report, candidate):
    require(
        report["mode"] == "offline_paper_archive_research"
        and report["source"] == history.SOURCE
        and report["live_orders_enabled"] is False
        and integer(report["input_bar_count"]) == DEV_BARS,
        "unexpected_development_report",
    )
    research = report["research"]
    require(
        research["config"]
        == {
            "train_bars": TRAIN,
            "test_bars": TEST,
            "min_train_fills": 1,
            "max_train_drawdown_bps": POLICY["max_drawdown_bps"],
        }
        and research["warmup_bars"] == WARMUP
        and research["unused_trailing_bars"] == 0
        and len(research["folds"]) == FOLDS,
        "wrong_fold_configuration",
    )
    returns = []
    fold_fills = []
    fold_fees = []
    active = positive = raw_positive = evaluated = fills = worst = halts = 0
    for i, fold in enumerate(research["folds"]):
        first = history.midnight(START) + (WARMUP + TRAIN + i * TEST) * STEP
        require(
            fold["fold"] == i + 1
            and fold["test_start_ms"] == first
            and fold["test_end_ms"] == first + TEST * STEP - 1
            and fold["train_start_ms"] == first - TRAIN * STEP
            and fold["train_end_ms"] == first - 1
            and [row["id"] for row in fold["training_candidates"]] == [candidate],
            "wrong_fold_scope",
        )
        chosen = fold["selected_strategy"]
        result = fold["test_result"]
        eligible = fold["training_candidates"][0]["eligible"]
        require(type(eligible) is bool, "invalid_training_eligibility")
        require(chosen == (candidate if eligible else None), "unexpected_selection")
        if chosen is None:
            require(result is None, "skipped_fold_has_result")
            returns.append(None)
            fold_fills.append(None)
            fold_fees.append(None)
            continue
        row = metrics(result, candidate)
        evaluated += 1
        active += int(row["fills"] > 0)
        positive += int(row["return_bps"] > 0)
        raw_positive += int(row["positive_equity_change"])
        fills += row["fills"]
        worst = max(worst, row["drawdown_bps"])
        halts += int(row["buys_halted"])
        returns.append(row["return_bps"])
        fold_fills.append(row["fills"])
        fold_fees.append(row["fees_atoms"])
    # Rust counts positive exact equity changes; rounded zero bps is not a
    # positive score for our more conservative screen.
    scores = [0 if value is None else value for value in returns]
    total = sum(scores)
    mean = None if not evaluated else (abs(total) // evaluated) * (-1 if total < 0 else 1)
    require(
        research["evaluated_folds"] == evaluated
        and research["skipped_folds"] == FOLDS - evaluated
        and research["positive_test_folds"] == raw_positive
        and research["mean_test_return_bps"] == mean
        and research["worst_test_drawdown_bps"] == (worst if evaluated else None),
        "fold_summary_mismatch",
    )
    blocks = [sum(scores[i : i + 6]) for i in range(0, FOLDS, 6)]
    reasons = []
    if active < POLICY["min_active_folds"]:
        reasons.append("insufficient_active_folds")
    if positive < POLICY["min_positive_folds"]:
        reasons.append("insufficient_positive_folds")
    if total < POLICY["min_mean_bps_all_folds"] * FOLDS:
        reasons.append("mean_return_below_threshold")
    if min(blocks) < POLICY["min_chronological_block_sum_bps"]:
        reasons.append("negative_chronological_block")
    if worst > POLICY["max_drawdown_bps"] or halts:
        reasons.append("risk_or_drawdown_limit")
    return {
        "eligible": not reasons,
        "reasons": reasons,
        "evaluated_folds": evaluated,
        "active_folds": active,
        "positive_folds_bps": positive,
        "positive_folds_exact_equity": raw_positive,
        "independent_fold_sum_bps": total,
        "chronological_block_sums_bps": blocks,
        "worst_drawdown_bps": worst,
        "fills": fills,
        "risk_halted_folds": halts,
        "fold_returns_bps": returns,
        "fold_fills": fold_fills,
        "fold_fees_atoms": fold_fees,
        "compounded_return_computed": False,
    }


def development_context(envelope):
    """Retrospective context only; never an input to candidate selection."""
    bars = envelope["scenario"]["bars"]
    require(len(bars) == DEV_BARS, "wrong_development_count")
    rows = []
    for i in range(FOLDS):
        offset = WARMUP + TRAIN + i * TEST
        start = history.midnight(START) + offset * STEP
        context = study.holdout_price_context(
            {"scenario": {"bars": bars[offset : offset + TEST]}}, start, TEST
        )
        rows.append({"fold": i + 1, **context})
    return rows


def paired_diagnostics(profiles, context):
    """Compare matching test windows without claiming a causal fee decomposition."""
    require(set(profiles) == set(COSTS) and len(context) == FOLDS, "wrong_paired_scope")
    baseline, stress = (profiles[name] for name in ("baseline", "stress"))
    groups = {
        regime: {
            "folds": 0,
            "both_evaluated": 0,
            "baseline_score_sum_bps": 0,
            "stress_score_sum_bps": 0,
            "baseline_active_folds": 0,
            "stress_active_folds": 0,
        }
        for regime in ("rising", "falling", "range")
    }
    result = {
        "both_evaluated": 0,
        "baseline_only_evaluated": 0,
        "stress_only_evaluated": 0,
        "neither_evaluated": 0,
        "stress_minus_baseline_paired_sum_bps": 0,
        "positive_baseline_to_nonpositive_stress_folds": 0,
        "different_fill_count_paired_folds": 0,
        "paired_baseline_fees_atoms": 0,
        "paired_stress_fees_atoms": 0,
        "quote_scale": study.TEMPLATE["quote_scale"],
        "retrospective_context_only": True,
        "same_execution_path_proven": False,
        "causal_cost_attribution_proven": False,
        "compounded_return_computed": False,
        "regimes": groups,
    }
    for profile in profiles.values():
        for field in ("fold_returns_bps", "fold_fills", "fold_fees_atoms"):
            require(len(profile[field]) == FOLDS, "wrong_paired_count")
    for i, row in enumerate(context):
        require(row["fold"] == i + 1 and row["regime"] in groups, "wrong_context_scope")
        group = groups[row["regime"]]
        group["folds"] += 1
        returns = [p["fold_returns_bps"][i] for p in (baseline, stress)]
        fills = [p["fold_fills"][i] for p in (baseline, stress)]
        fees = [p["fold_fees_atoms"][i] for p in (baseline, stress)]
        for value, filled, fee in zip(returns, fills, fees):
            if value is None:
                require(filled is None and fee is None, "unexpected_skipped_cost")
            else:
                integer(value)
                integer(filled, 0)
                integer(fee, 0)
        left, right = returns
        group["baseline_score_sum_bps"] += 0 if left is None else left
        group["stress_score_sum_bps"] += 0 if right is None else right
        group["baseline_active_folds"] += int(bool(fills[0]))
        group["stress_active_folds"] += int(bool(fills[1]))
        if left is None or right is None:
            if left is None and right is None:
                result["neither_evaluated"] += 1
            elif right is None:
                result["baseline_only_evaluated"] += 1
            else:
                result["stress_only_evaluated"] += 1
            continue
        result["both_evaluated"] += 1
        group["both_evaluated"] += 1
        result["stress_minus_baseline_paired_sum_bps"] += right - left
        result["positive_baseline_to_nonpositive_stress_folds"] += int(left > 0 >= right)
        result["different_fill_count_paired_folds"] += int(fills[0] != fills[1])
        result["paired_baseline_fees_atoms"] += fees[0]
        result["paired_stress_fees_atoms"] += fees[1]
    return result


def select(diagnostics):
    require([row["id"] for row in diagnostics] == [c["id"] for c in CANDIDATES], "wrong_candidates")
    ranked = []
    for row in diagnostics:
        profiles = row["profiles"]
        require(set(profiles) == set(COSTS), "wrong_cost_profiles")
        if all(profile["eligible"] for profile in profiles.values()):
            score = min(p["independent_fold_sum_bps"] for p in profiles.values())
            worst = max(p["worst_drawdown_bps"] for p in profiles.values())
            ranked.append((-score, worst, row["id"]))
    return min(ranked)[2] if ranked else None


def holdout_pass(row):
    return (
        row["return_bps"] > 0
        and row["fills"] >= POLICY["min_holdout_fills"]
        and row["drawdown_bps"] <= POLICY["max_drawdown_bps"]
        and row["buys_halted"] is False
    )


def run(binary, output, *, downloader=history.download_day, runner=study.run_research):
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_binary")
    pinned = suite.executable_digest(binary)
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    output.mkdir(mode=0o700)
    receipts = output / "receipts"
    receipts.mkdir(mode=0o700)
    cfg = template()
    template_sha = study.publish(output / "template.json", cfg)
    start_ms = history.midnight(START)
    holdout_start = start_ms + DEV_BARS * STEP
    holdout_end = holdout_start + HOLDOUT_BARS * STEP - 1
    experiment_sha = study.publish(
        output / "experiment.json",
        {
            "version": 1,
            **SAFETY,
            "symbol": study.SYMBOL,
            "interval": study.INTERVAL,
            "start": START.isoformat(),
            "development_days": DEV_DAYS,
            "holdout_days": HOLDOUT_DAYS,
            "warmup_bars": WARMUP,
            "train_bars": TRAIN,
            "test_bars": TEST,
            "folds": FOLDS,
            "cost_profiles": COSTS,
            "policy": POLICY,
            "template_sha256": template_sha,
            "binary_sha256": pinned,
        },
    )
    history.sync_directory(output)
    print(f"Fixed experiment SHA-256: {experiment_sha}", flush=True)
    selection = [
        "--train-bars",
        str(TRAIN),
        "--min-train-fills",
        "1",
        "--max-train-drawdown-bps",
        str(POLICY["max_drawdown_bps"]),
    ]

    def invoke(command, envelope, args, label, root):
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        path = root / f"{label}-input.json"
        study.publish(path, envelope)
        result, raw = runner(binary, command, ["--input", str(path), *args], root)
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        require(result["live_orders_enabled"] is False, "unexpected_execution_flag")
        history.write_new(output / f"{label}.json", raw)
        return result, history.sha256(raw)

    with tempfile.TemporaryDirectory(prefix="dual-cost-paper-study-") as tmp:
        root = Path(tmp)
        raw = root / "raw"
        raw.mkdir(mode=0o700)
        days = [
            study.collect_day(START + timedelta(days=i), raw, receipts, downloader=downloader)
            for i in range(DEV_DAYS)
        ]
        development, dev_sha = study.export_envelope(
            output, raw, days, "development", start=START, template=cfg
        )
        require(len(development["scenario"]["bars"]) == DEV_BARS, "wrong_development_count")
        context = development_context(development)
        context_sha = study.publish(output / "development-market-context.json", context)
        diagnostics = []
        for candidate in CANDIDATES:
            profiles = {}
            for profile in COSTS:
                label = f"walk-{candidate['id']}-{profile}"
                walk, sha = invoke(
                    "paper-walk-forward",
                    variant(development, candidate, profile),
                    ["--archive-input", "--test-bars", str(TEST), *selection],
                    label,
                    root,
                )
                profiles[profile] = {**assess(walk, candidate["id"]), "report_sha256": sha}
            diagnostics.append(
                {
                    "id": candidate["id"],
                    "profiles": profiles,
                    "paired_diagnostics": paired_diagnostics(profiles, context),
                }
            )
        best = select(diagnostics)
        plans = {}
        if best is not None:
            candidate = next(c for c in CANDIDATES if c["id"] == best)
            for profile in COSTS:
                plan, sha = invoke(
                    "paper-holdout-plan",
                    variant(development, candidate, profile),
                    ["--holdout-bars", str(HOLDOUT_BARS), *selection],
                    f"plan-{profile}",
                    root,
                )
                require(
                    plan["mode"] == "offline_paper_holdout_plan"
                    and plan["source"] == history.SOURCE
                    and plan["development_bar_count"] == DEV_BARS
                    and plan["holdout_start_ms"] == holdout_start
                    and plan["holdout_end_ms"] == holdout_end
                    and plan["selected_strategy"] in (best, None),
                    "unexpected_holdout_plan",
                )
                if plan["selected_strategy"] is None:
                    plans = {}
                    break
                plans[profile] = sha
        frozen = best if set(plans) == set(COSTS) else None
        screen = {
            **SAFETY,
            "version": 1,
            "experiment_sha256": experiment_sha,
            "development_manifest_sha256": dev_sha,
            "development_market_context_sha256": context_sha,
            "development_bars": DEV_BARS,
            "cash_reference_return_bps": 0,
            "candidates": diagnostics,
            "ranked_best": best,
            "selected_strategy": frozen,
            "holdout_plan_sha256": plans,
        }
        screen_sha = study.publish(output / "screen.json", screen)
        history.sync_directory(output)
        print(f"Frozen screen SHA-256: {screen_sha}", flush=True)
        result = {
            **SAFETY,
            "version": 1,
            "mode": "fixed_dual_cost_paper_research",
            "experiment_sha256": experiment_sha,
            "screen_sha256": screen_sha,
            "development_bars": DEV_BARS,
            "candidate_profile_fold_evaluations": len(CANDIDATES) * len(COSTS) * FOLDS,
            "selected_strategy": frozen,
            "reserved_data_requested": False,
            "decision": "cash_reference_no_candidate",
            "cash_reference_return_bps": 0,
        }
        if frozen is not None:
            for i in range(DEV_DAYS, DEV_DAYS + HOLDOUT_DAYS):
                days.append(
                    study.collect_day(
                        START + timedelta(days=i),
                        raw,
                        receipts,
                        downloader=downloader,
                        cross_check=True,
                    )
                )
            full, full_sha = study.export_envelope(
                output, raw, days, "full", start=START, template=cfg
            )
            require(
                full["source_id"] == development["source_id"]
                and full["scenario"]["bars"][:DEV_BARS] == development["scenario"]["bars"]
                and len(full["scenario"]["bars"]) == DEV_BARS + HOLDOUT_BARS,
                "development_prefix_changed",
            )
            tested = {}
            for profile, sha in plans.items():
                holdout, report_sha = invoke(
                    "paper-holdout-evaluate",
                    variant(full, candidate, profile),
                    [
                        "--plan",
                        str(output / f"plan-{profile}.json"),
                        "--expected-plan-sha256",
                        sha,
                    ],
                    f"holdout-{profile}",
                    root,
                )
                require(
                    holdout["mode"] == "offline_paper_final_holdout"
                    and holdout["selected_strategy"] == frozen
                    and holdout["holdout_start_ms"] == holdout_start
                    and holdout["holdout_end_ms"] == holdout_end,
                    "unexpected_holdout_result",
                )
                row = metrics(holdout["holdout_result"], frozen)
                tested[profile] = {
                    **row,
                    "report_sha256": report_sha,
                    "thresholds_met": holdout_pass(row),
                }
            result.update(
                reserved_data_requested=True,
                holdout_bars=HOLDOUT_BARS,
                full_manifest_sha256=full_sha,
                market_context=study.holdout_price_context(full, holdout_start, HOLDOUT_BARS),
                holdout=tested,
                decision=(
                    "candidate_for_further_research_only"
                    if all(row["thresholds_met"] for row in tested.values())
                    else "blocked"
                ),
            )
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        study.publish(output / "result.json", result)
        history.sync_directory(receipts)
        history.sync_directory(output)
        history.sync_directory(output.parent)
        return {**result, "candidates": diagnostics}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(archive.canonical(run(args.binary, args.output)))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Dual-cost paper research refused; preserve evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
