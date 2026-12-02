"""Fixed dual-cost public-history PAPER research, never a trading signal service."""

import argparse
import copy
import os
import sys
import tempfile
from dataclasses import dataclass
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
CONFIRMATION_CANDIDATES = [
    {
        "id": "channel-control",
        "strategy": {"kind": "donchian_breakout", "entry_period": 20, "exit_period": 10},
    },
    {
        "id": "channel-confirmed",
        "strategy": {
            "kind": "confirmed_channel",
            "entry_period": 20,
            "exit_period": 10,
            "min_volume_ratio_bps": 12_000,
            "max_signal_range_bps": 200,
        },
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


@dataclass(frozen=True)
class Experiment:
    name: str
    interval: str
    start: date
    development_days: int
    holdout_days: int
    warmup: int
    train: int
    test: int
    folds: int
    block_size: int
    base_asset: str = "BTC"
    buy_lots: int = 100_000

    @property
    def symbol(self):
        return self.base_asset + "USDT"

    @property
    def source_id(self):
        cfg = history.identity(self.symbol, self.interval)
        return archive.digest("daily-file-research-identity-v1", cfg)

    @property
    def step(self):
        return archive.INTERVALS[self.interval]

    @property
    def bars_per_day(self):
        return history.DAY_MS // self.step

    @property
    def development_bars(self):
        return self.development_days * self.bars_per_day

    @property
    def holdout_bars(self):
        return self.holdout_days * self.bars_per_day

    @property
    def policy(self):
        return {
            **POLICY,
            "min_active_folds": (2 * self.folds + 2) // 3,
            "min_positive_folds": self.folds // 2 + 1,
        }


HOURLY = Experiment(
    "original_hourly", "1h", START, DEV_DAYS, HOLDOUT_DAYS, WARMUP, TRAIN, TEST, FOLDS, 6
)
FOUR_HOUR = Experiment("later_four_hour", "4h", date(2025, 10, 16), 112, 14, 48, 120, 24, 21, 7)
MATCHED_BTC = Experiment("matched_btc_hourly", "1h", date(2026, 2, 19), 56, 7, 48, 144, 48, 24, 6)
MATCHED_ETH = Experiment(
    "matched_eth_hourly",
    "1h",
    date(2026, 2, 19),
    56,
    7,
    48,
    144,
    48,
    24,
    6,
    base_asset="ETH",
    buy_lots=3_000_000,
)


CONFIRMED_CHANNEL = Experiment(
    "confirmed_channel_hourly", "1h", date(2026, 4, 23), 56, 7, 48, 144, 48, 24, 6
)
EXPERIMENTS = (HOURLY, FOUR_HOUR, MATCHED_BTC, MATCHED_ETH, CONFIRMED_CHANNEL)


def validate_experiment(experiment):
    require(experiment in EXPERIMENTS, "unknown_experiment")
    require(
        experiment.development_bars
        == experiment.warmup + experiment.train + experiment.test * experiment.folds
        and experiment.folds % experiment.block_size == 0,
        "invalid_experiment_geometry",
    )


def require(condition, reason):
    study.require(condition, reason)


def integer(value, minimum=None, maximum=None):
    require(type(value) is int, "invalid_metric_type")
    require(minimum is None or value >= minimum, "metric_below_bound")
    require(maximum is None or value <= maximum, "metric_above_bound")
    return value


def candidate_grid(experiment=HOURLY):
    validate_experiment(experiment)
    grid = CONFIRMATION_CANDIDATES if experiment == CONFIRMED_CHANNEL else CANDIDATES
    return copy.deepcopy(grid)


def template(experiment=HOURLY):
    validate_experiment(experiment)
    cfg = copy.deepcopy(study.TEMPLATE)
    cfg.update(
        timeframe=experiment.interval,
        warmup_bars=experiment.warmup,
        strategies=candidate_grid(experiment),
    )
    cfg["market"]["base_asset"] = experiment.base_asset
    cfg["execution"]["buy_lots"] = experiment.buy_lots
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


def assess(report, candidate, *, experiment=HOURLY):
    validate_experiment(experiment)
    policy = experiment.policy
    require(
        report["mode"] == "offline_paper_archive_research"
        and report["source"] == history.SOURCE
        and report["source_id"] == experiment.source_id
        and report["live_orders_enabled"] is False
        and integer(report["input_bar_count"]) == experiment.development_bars,
        "unexpected_development_report",
    )
    research = report["research"]
    require(
        research["base_asset"] == experiment.base_asset
        and research["quote_asset"] == "USDT"
        and research["quote_scale"] == study.TEMPLATE["quote_scale"],
        "wrong_research_market",
    )
    require(
        research["config"]
        == {
            "train_bars": experiment.train,
            "test_bars": experiment.test,
            "min_train_fills": 1,
            "max_train_drawdown_bps": policy["max_drawdown_bps"],
        }
        and research["warmup_bars"] == experiment.warmup
        and research["unused_trailing_bars"] == 0
        and len(research["folds"]) == experiment.folds,
        "wrong_fold_configuration",
    )
    returns = []
    fold_fills = []
    fold_fees = []
    active = positive = raw_positive = evaluated = fills = worst = halts = 0
    for i, fold in enumerate(research["folds"]):
        offset = experiment.warmup + experiment.train + i * experiment.test
        first = history.midnight(experiment.start) + offset * experiment.step
        require(
            fold["fold"] == i + 1
            and fold["test_start_ms"] == first
            and fold["test_end_ms"] == first + experiment.test * experiment.step - 1
            and fold["train_start_ms"] == first - experiment.train * experiment.step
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
        and research["skipped_folds"] == experiment.folds - evaluated
        and research["positive_test_folds"] == raw_positive
        and research["mean_test_return_bps"] == mean
        and research["worst_test_drawdown_bps"] == (worst if evaluated else None),
        "fold_summary_mismatch",
    )
    blocks = [
        sum(scores[i : i + experiment.block_size])
        for i in range(0, experiment.folds, experiment.block_size)
    ]
    reasons = []
    if active < policy["min_active_folds"]:
        reasons.append("insufficient_active_folds")
    if positive < policy["min_positive_folds"]:
        reasons.append("insufficient_positive_folds")
    if total < policy["min_mean_bps_all_folds"] * experiment.folds:
        reasons.append("mean_return_below_threshold")
    if min(blocks) < policy["min_chronological_block_sum_bps"]:
        reasons.append("negative_chronological_block")
    if worst > policy["max_drawdown_bps"] or halts:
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


def development_context(envelope, *, experiment=HOURLY):
    """Retrospective context only; never an input to candidate selection."""
    validate_experiment(experiment)
    bars = envelope["scenario"]["bars"]
    require(len(bars) == experiment.development_bars, "wrong_development_count")
    rows = []
    for i in range(experiment.folds):
        offset = experiment.warmup + experiment.train + i * experiment.test
        start = history.midnight(experiment.start) + offset * experiment.step
        context = study.holdout_price_context(
            {"scenario": {"bars": bars[offset : offset + experiment.test]}},
            start,
            experiment.test,
            interval=experiment.interval,
        )
        rows.append({"fold": i + 1, **context})
    return rows


def pretest_context(envelope, *, experiment=HOURLY):
    """Classify only closed bars strictly before each test; never read test prices."""
    validate_experiment(experiment)
    bars = envelope["scenario"]["bars"]
    require(len(bars) == experiment.development_bars, "wrong_development_count")
    rows = []
    for i in range(experiment.folds):
        offset = experiment.warmup + experiment.train + i * experiment.test
        start = history.midnight(experiment.start) + offset * experiment.step
        lookback = offset - experiment.test
        require(lookback >= 0, "insufficient_pretest_history")
        context = study.holdout_price_context(
            {"scenario": {"bars": bars[lookback:offset]}},
            start - experiment.test * experiment.step,
            experiment.test,
            interval=experiment.interval,
        )
        require(context["end_close_ms"] == start - 1, "pretest_context_cutoff_mismatch")
        rows.append({"fold": i + 1, "test_start_ms": start, **context})
    return rows


def regime_transitions(prior, realized, *, experiment=HOURLY):
    """Describe prior-to-test regime transitions, not a fitted classifier."""
    validate_experiment(experiment)
    require(len(prior) == len(realized) == experiment.folds, "wrong_transition_count")
    regimes = ("rising", "falling", "range")
    matrix = {left: {right: 0 for right in regimes} for left in regimes}
    for i, (left, right) in enumerate(zip(prior, realized)):
        offset = experiment.warmup + experiment.train + i * experiment.test
        start = history.midnight(experiment.start) + offset * experiment.step
        span = experiment.test * experiment.step
        require(
            left["fold"] == right["fold"] == i + 1
            and left["test_start_ms"] == right["start_open_ms"] == start
            and left["start_open_ms"] == start - span
            and left["end_close_ms"] == start - 1
            and right["end_close_ms"] == start + span - 1
            and left["bars"] == right["bars"] == experiment.test
            and left["regime"] in regimes
            and right["regime"] in regimes,
            "wrong_transition_scope",
        )
        matrix[left["regime"]][right["regime"]] += 1
    return {
        "method": "fixed_pretest_vs_realized_price_context_v1",
        "lookback_bars": experiment.test,
        "folds": experiment.folds,
        "counts": matrix,
        "same_regime_folds": sum(matrix[name][name] for name in regimes),
        "selection_uses_context": False,
        "predictive_validity_proven": False,
        "real_time_data_availability_verified": False,
    }


def paired_diagnostics(profiles, context, *, experiment=HOURLY):
    """Compare matching test windows without claiming a causal fee decomposition."""
    validate_experiment(experiment)
    require(set(profiles) == set(COSTS) and len(context) == experiment.folds, "wrong_paired_scope")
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
            require(len(profile[field]) == experiment.folds, "wrong_paired_count")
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


def compare_confirmation(diagnostics):
    """Compare the two fixed hypotheses on matching chronological test windows."""
    exp = CONFIRMED_CHANNEL
    require(
        [row["id"] for row in diagnostics] == [item["id"] for item in candidate_grid(exp)],
        "wrong_confirmation_candidates",
    )
    control, confirmed = (row["profiles"] for row in diagnostics)
    require(set(control) == set(confirmed) == set(COSTS), "wrong_confirmation_costs")
    result = {}
    for profile in COSTS:
        left, right = control[profile], confirmed[profile]
        for row in (left, right):
            require(
                all(
                    len(row[key]) == exp.folds
                    for key in ("fold_returns_bps", "fold_fills", "fold_fees_atoms")
                ),
                "wrong_confirmation_fold_count",
            )
        both = control_only = confirmed_only = neither = better = worse = tied = 0
        paired_sum = all_sum = fill_delta = fee_delta = 0
        rows = []
        for i in range(exp.folds):
            a, b = left["fold_returns_bps"][i], right["fold_returns_bps"][i]
            af, bf = left["fold_fills"][i], right["fold_fills"][i]
            ac, bc = left["fold_fees_atoms"][i], right["fold_fees_atoms"][i]
            for score, fills, fees in ((a, af, ac), (b, bf, bc)):
                if score is None:
                    require(fills is None and fees is None, "unexpected_skipped_cost")
                else:
                    integer(score)
                    integer(fills, 0)
                    integer(fees, 0)
            delta = (b or 0) - (a or 0)
            all_sum += delta
            fill_delta += (bf or 0) - (af or 0)
            fee_delta += (bc or 0) - (ac or 0)
            if a is not None and b is not None:
                both += 1
                paired_sum += delta
                better += int(delta > 0)
                worse += int(delta < 0)
                tied += int(delta == 0)
            elif a is not None:
                control_only += 1
            elif b is not None:
                confirmed_only += 1
            else:
                neither += 1
            rows.append(
                {
                    "fold": i + 1,
                    "control_return_bps": a,
                    "confirmed_return_bps": b,
                    "score_delta_bps_skipped_as_zero": delta,
                }
            )
        require(
            all_sum == right["independent_fold_sum_bps"] - left["independent_fold_sum_bps"],
            "confirmation_score_mismatch",
        )
        result[profile] = {
            "both_evaluated": both,
            "control_only_evaluated": control_only,
            "confirmed_only_evaluated": confirmed_only,
            "neither_evaluated": neither,
            "paired_improved_folds": better,
            "paired_worsened_folds": worse,
            "paired_tied_folds": tied,
            "paired_score_delta_bps": paired_sum,
            "all_fold_score_delta_bps_skipped_as_zero": all_sum,
            "fill_count_delta": fill_delta,
            "modeled_fee_atoms_delta": fee_delta,
            "folds": rows,
        }
    return {
        "method": "fixed_confirmed_minus_control_v1",
        "selection_uses_comparison": False,
        "causal_filter_effect_proven": False,
        "compounded_return_computed": False,
        "profiles": result,
    }


def select(diagnostics, *, experiment=HOURLY):
    expected = [candidate["id"] for candidate in candidate_grid(experiment)]
    require([row["id"] for row in diagnostics] == expected, "wrong_candidates")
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


def run(
    binary,
    output,
    *,
    downloader=history.download_day,
    runner=study.run_research,
    experiment=HOURLY,
):
    validate_experiment(experiment)
    policy = experiment.policy
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_binary")
    pinned = suite.executable_digest(binary)
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    output.mkdir(mode=0o700)
    receipts = output / "receipts"
    receipts.mkdir(mode=0o700)
    cfg = template(experiment)
    candidates = cfg["strategies"]
    template_sha = study.publish(output / "template.json", cfg)
    start_ms = history.midnight(experiment.start)
    holdout_start = start_ms + experiment.development_bars * experiment.step
    holdout_end = holdout_start + experiment.holdout_bars * experiment.step - 1
    experiment_sha = study.publish(
        output / "experiment.json",
        {
            "version": 1,
            **SAFETY,
            "symbol": experiment.symbol,
            "interval": experiment.interval,
            "buy_lots": experiment.buy_lots,
            "experiment": experiment.name,
            "chronological_block_size": experiment.block_size,
            "start": experiment.start.isoformat(),
            "development_days": experiment.development_days,
            "holdout_days": experiment.holdout_days,
            "warmup_bars": experiment.warmup,
            "train_bars": experiment.train,
            "test_bars": experiment.test,
            "folds": experiment.folds,
            "cost_profiles": COSTS,
            "policy": policy,
            "template_sha256": template_sha,
            "binary_sha256": pinned,
        },
    )
    history.sync_directory(output)
    print(f"Fixed experiment SHA-256: {experiment_sha}", flush=True)
    selection = [
        "--train-bars",
        str(experiment.train),
        "--min-train-fills",
        "1",
        "--max-train-drawdown-bps",
        str(policy["max_drawdown_bps"]),
    ]

    def invoke(command, envelope, args, label, root):
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        path = root / f"{label}-input.json"
        study.publish(path, envelope)
        result, raw = runner(binary, command, ["--input", str(path), *args], root)
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        require(result["live_orders_enabled"] is False, "unexpected_execution_flag")
        require(
            envelope["source"] == result["source"] == history.SOURCE
            and envelope["source_id"] == result["source_id"] == experiment.source_id,
            "research_source_mismatch",
        )
        if command == "paper-holdout-plan":
            require(
                result["development_archive_head"] == envelope["archive_head_sha256"]
                and result["development_range_end"] == envelope["range_end_sha256"],
                "plan_source_mismatch",
            )
        else:
            require(
                result["archive_head_sha256"] == envelope["archive_head_sha256"]
                and result["range_end_sha256"] == envelope["range_end_sha256"],
                "report_source_mismatch",
            )
        history.write_new(output / f"{label}.json", raw)
        return result, history.sha256(raw)

    with tempfile.TemporaryDirectory(prefix="dual-cost-paper-study-") as tmp:
        root = Path(tmp)
        # Preserve the verified compressed source days and checksum receipts
        # so this experiment can be replayed without another network request.
        raw = output / "public-history"
        raw.mkdir(mode=0o700)
        days = [
            study.collect_day(
                experiment.start + timedelta(days=i),
                raw,
                receipts,
                downloader=downloader,
                interval=experiment.interval,
                symbol=experiment.symbol,
            )
            for i in range(experiment.development_days)
        ]
        development, dev_sha = study.export_envelope(
            output,
            raw,
            days,
            "development",
            start=experiment.start,
            template=cfg,
            interval=experiment.interval,
            symbol=experiment.symbol,
        )
        require(
            len(development["scenario"]["bars"]) == experiment.development_bars,
            "wrong_development_count",
        )
        context = development_context(development, experiment=experiment)
        context_sha = study.publish(output / "development-market-context.json", context)
        prior = pretest_context(development, experiment=experiment)
        prior_sha = study.publish(output / "pretest-market-context.json", prior)
        transitions = regime_transitions(prior, context, experiment=experiment)
        transition_sha = study.publish(output / "regime-transitions.json", transitions)
        diagnostics = []
        for candidate in candidates:
            profiles = {}
            for profile in COSTS:
                label = f"walk-{candidate['id']}-{profile}"
                walk, sha = invoke(
                    "paper-walk-forward",
                    variant(development, candidate, profile),
                    ["--archive-input", "--test-bars", str(experiment.test), *selection],
                    label,
                    root,
                )
                profiles[profile] = {
                    **assess(walk, candidate["id"], experiment=experiment),
                    "report_sha256": sha,
                }
            diagnostics.append(
                {
                    "id": candidate["id"],
                    "profiles": profiles,
                    "paired_diagnostics": paired_diagnostics(
                        profiles, context, experiment=experiment
                    ),
                    "pretest_regime_diagnostics": {
                        **paired_diagnostics(profiles, prior, experiment=experiment),
                        "classification_uses_only_pretest_bars": True,
                        "selection_uses_context": False,
                    },
                }
            )
        best = select(diagnostics, experiment=experiment)
        plans = {}
        if best is not None:
            candidate = next(c for c in candidates if c["id"] == best)
            for profile in COSTS:
                plan, sha = invoke(
                    "paper-holdout-plan",
                    variant(development, candidate, profile),
                    ["--holdout-bars", str(experiment.holdout_bars), *selection],
                    f"plan-{profile}",
                    root,
                )
                require(
                    plan["mode"] == "offline_paper_holdout_plan"
                    and plan["source"] == history.SOURCE
                    and plan["development_bar_count"] == experiment.development_bars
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
            "pretest_market_context_sha256": prior_sha,
            "regime_transitions_sha256": transition_sha,
            "regime_transitions": transitions,
            "development_bars": experiment.development_bars,
            "cash_reference_return_bps": 0,
            "candidates": diagnostics,
            "ranked_best": best,
            "selected_strategy": frozen,
            "holdout_plan_sha256": plans,
        }
        if experiment == CONFIRMED_CHANNEL:
            screen["confirmation_comparison"] = compare_confirmation(diagnostics)
        screen_sha = study.publish(output / "screen.json", screen)
        history.sync_directory(output)
        print(f"Frozen screen SHA-256: {screen_sha}", flush=True)
        result = {
            **SAFETY,
            "version": 1,
            "mode": "fixed_dual_cost_paper_research",
            "experiment": experiment.name,
            "symbol": experiment.symbol,
            "interval": experiment.interval,
            "buy_lots": experiment.buy_lots,
            "experiment_sha256": experiment_sha,
            "screen_sha256": screen_sha,
            "development_bars": experiment.development_bars,
            "candidate_profile_fold_evaluations": len(candidates) * len(COSTS) * experiment.folds,
            "selected_strategy": frozen,
            "reserved_data_requested": False,
            "decision": "cash_reference_no_candidate",
            "cash_reference_return_bps": 0,
        }
        if experiment == CONFIRMED_CHANNEL:
            result["confirmation_comparison"] = screen["confirmation_comparison"]
        if frozen is not None:
            for i in range(
                experiment.development_days, experiment.development_days + experiment.holdout_days
            ):
                days.append(
                    study.collect_day(
                        experiment.start + timedelta(days=i),
                        raw,
                        receipts,
                        downloader=downloader,
                        cross_check=True,
                        interval=experiment.interval,
                        symbol=experiment.symbol,
                    )
                )
            full, full_sha = study.export_envelope(
                output,
                raw,
                days,
                "full",
                start=experiment.start,
                template=cfg,
                interval=experiment.interval,
                symbol=experiment.symbol,
            )
            require(
                full["source_id"] == development["source_id"]
                and full["scenario"]["bars"][: experiment.development_bars]
                == development["scenario"]["bars"]
                and len(full["scenario"]["bars"])
                == experiment.development_bars + experiment.holdout_bars,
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
                holdout_bars=experiment.holdout_bars,
                full_manifest_sha256=full_sha,
                market_context=study.holdout_price_context(
                    full, holdout_start, experiment.holdout_bars, interval=experiment.interval
                ),
                holdout=tested,
                decision=(
                    "candidate_for_further_research_only"
                    if all(row["thresholds_met"] for row in tested.values())
                    else "blocked"
                ),
            )
        require(suite.executable_digest(binary) == pinned, "research_binary_changed")
        result["retained_public_history"] = True
        result["receipt_sha256"] = {
            day["date"]: history.sha256(
                history.read_regular(receipts / f"{day['date']}.json", 16 * 1024)
            )
            for day in days
        }
        result_sha = study.publish(output / "result.json", result)
        print(f"Result SHA-256: {result_sha}", flush=True)
        history.sync_directory(raw)
        history.sync_directory(receipts)
        history.sync_directory(output)
        history.sync_directory(output.parent)
        return {**result, "regime_transitions": transitions, "candidates": diagnostics}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument("--four-hour-followup", action="store_true")
    profiles.add_argument("--matched-market", choices=("BTCUSDT", "ETHUSDT"))
    profiles.add_argument("--confirmed-channel-study", action="store_true")
    args = parser.parse_args(argv)
    if args.confirmed_channel_study:
        experiment = CONFIRMED_CHANNEL
    elif args.matched_market:
        experiment = MATCHED_BTC if args.matched_market == "BTCUSDT" else MATCHED_ETH
    else:
        experiment = FOUR_HOUR if args.four_hour_followup else HOURLY
    try:
        print(archive.canonical(run(args.binary, args.output, experiment=experiment)))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Dual-cost paper research refused; preserve evidence.\n")


if __name__ == "__main__":
    raise SystemExit(main())
