"""Continuous-account diagnostics on previously examined hourly paper data."""

import argparse
import copy
import json
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from fractions import Fraction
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
REFERENCE_ID = "fixed-entry-reference"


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


def signed_bps(delta, reference):
    """Use the same truncation toward zero as the Rust paper ledger."""
    consensus.integer(delta)
    consensus.integer(reference, 1)
    return (abs(delta) * 10_000 // reference) * (-1 if delta < 0 else 1)


def path_diagnostics(curve, initial, block_bars):
    """Describe one continuously carried account, not independent-fold sums."""
    consensus.integer(initial, 1)
    consensus.integer(block_bars, 1)
    require(curve and len(curve) % block_bars == 0, "wrong_path_block_count")
    peak = previous = opening = initial
    maximum_drawdown = below_peak = longest = current = below_initial = 0
    positive = negative = flat = 0
    blocks = []
    for index, point in enumerate(curve):
        equity = consensus.integer(point["equity_atoms"], 0)
        peak = max(peak, equity)
        maximum_drawdown = max(maximum_drawdown, (peak - equity) * 10_000 // peak)
        current = current + 1 if equity < peak else 0
        below_peak += int(equity < peak)
        longest = max(longest, current)
        below_initial += int(equity < initial)
        positive += int(equity > previous)
        negative += int(equity < previous)
        flat += int(equity == previous)
        previous = equity
        if (index + 1) % block_bars == 0:
            blocks.append(
                {
                    "block": len(blocks) + 1,
                    "bars": block_bars,
                    "start_equity_atoms": opening,
                    "end_equity_atoms": equity,
                    "marked_pnl_atoms": equity - opening,
                    "return_bps": signed_bps(equity - opening, opening) if opening else None,
                }
            )
            opening = equity
    return {
        "bars": len(curve),
        "close_only_max_drawdown_bps": maximum_drawdown,
        "below_prior_peak_closes": below_peak,
        "below_initial_cash_closes": below_initial,
        "longest_below_peak_streak_bars": longest,
        "ending_below_peak_streak_bars": current,
        "positive_close_changes": positive,
        "negative_close_changes": negative,
        "flat_close_changes": flat,
        "positive_blocks": sum(row["marked_pnl_atoms"] > 0 for row in blocks),
        "negative_blocks": sum(row["marked_pnl_atoms"] < 0 for row in blocks),
        "blocks": blocks,
        "intrabar_path_verified": False,
    }


def closing_marks(cfg):
    """Convert exact source closes to quote atoms per lot without rounding."""
    scale = consensus.integer(cfg["quote_scale"], 0, 18)
    lot = Fraction(archive.decimal_text(cfg["market"]["lot_size"], positive=True))
    tick = Fraction(archive.decimal_text(cfg["market"]["price_tick"], positive=True))
    units = lot * 10**scale
    require((tick * units).denominator == 1, "nonintegral_tick_lot")
    marks = []
    for bar in cfg["bars"][cfg["warmup_bars"] :]:
        price = Fraction(archive.decimal_text(bar["close"], positive=True))
        value = price * units
        require(price % tick == 0 and value.denominator == 1, "off_grid_mark")
        marks.append(consensus.integer(value.numerator, 1, (1 << 64) - 1))
    return marks


def fill_accounting(attempts, initial, *, start, end, step, fee_bps, marks=None, curve=None):
    """Reconstruct cost basis, realized P&L and each supplied marked close."""
    consensus.integer(initial, 1)
    consensus.integer(fee_bps, 0, 10_000)
    require((marks is None) == (curve is None), "missing_mark_audit_input")
    cash = initial
    lots = buy_notional = sell_notional = fees = fills = basis = realized = 0
    checkpoints = {}
    previous_execution = None
    for item in attempts:
        side = item["side"]
        require(side in ("Buy", "Sell"), "invalid_fill_side")
        filled = consensus.integer(item["filled_lots"], 0)
        requested = consensus.integer(item["requested_lots"], 1)
        fee = consensus.integer(item["fee_atoms"], 0)
        price = item["fill_price_atoms_per_lot"]
        signal = consensus.integer(item["signal_ms"], start, end)
        require((signal - start + 1) % step == 0, "invalid_signal_boundary")
        execution = item["execution_ms"]
        if execution is not None:
            execution = consensus.integer(execution, start, end)
            require(
                execution > signal
                and (execution - start) % step == 0
                and (previous_execution is None or execution > previous_execution),
                "invalid_fill_chronology",
            )
            previous_execution = execution
        require(filled <= requested, "fill_exceeds_request")
        if not filled:
            require(fee == 0 and price is None, "nonfill_has_cost")
            continue
        require(execution is not None, "fill_without_execution")
        price = consensus.integer(price, 1)
        gross = filled * price
        require(fee == (gross * fee_bps + 9999) // 10_000, "fill_fee_formula_mismatch")
        if side == "Buy":
            lots += filled
            cash -= gross + fee
            basis += gross + fee
            buy_notional += gross
        else:
            require(0 < filled <= lots and fee <= gross, "invalid_reconstructed_sale")
            allocated_basis = basis * filled // lots
            basis -= allocated_basis
            lots -= filled
            cash += gross - fee
            realized += gross - fee - allocated_basis
            sell_notional += gross
        require(cash >= 0 and lots >= 0, "invalid_reconstructed_account")
        require(initial + realized == cash + basis, "reconstructed_basis_mismatch")
        checkpoints[execution] = (cash, lots)
        fees += fee
        fills += 1
    if marks is not None:
        require(len(marks) == len(curve) > 0, "mark_audit_count_mismatch")
        running_cash, running_lots = initial, 0
        for i, (mark, point) in enumerate(zip(marks, curve)):
            stamp = start + i * step
            running_cash, running_lots = checkpoints.get(stamp, (running_cash, running_lots))
            require(
                point["at_ms"] == stamp + step - 1
                and point["equity_atoms"] == running_cash + running_lots * mark,
                "reconstructed_marked_equity_mismatch",
            )
        require(
            running_cash == cash and running_lots == lots and point["at_ms"] == end,
            "mark_audit_terminal_mismatch",
        )
    return {
        "reconstructed_cash_atoms": cash,
        "reconstructed_remaining_lots": lots,
        "reconstructed_cost_basis_atoms": basis,
        "reconstructed_realized_pnl_atoms": realized,
        "reconstructed_unrealized_pnl_atoms": None if marks is None else lots * marks[-1] - basis,
        "audited_close_count": 0 if marks is None else len(marks),
        "buy_notional_atoms": buy_notional,
        "sell_notional_atoms": sell_notional,
        "gross_turnover_atoms": buy_notional + sell_notional,
        "gross_turnover_bps_of_initial_cash": (buy_notional + sell_notional) * 10_000 // initial,
        "fees_atoms": fees,
        "fees_bps_of_initial_cash": fees * 10_000 // initial,
        "fills": fills,
    }


def audit_execution(cfg, attempts, *, start, end, step):
    """Check reported attempts against the fixed market-fill assumptions."""
    execution = cfg["execution"]
    require(execution["style"] == {"kind": "market"}, "unsupported_execution_audit_style")
    delay = consensus.integer(execution["delay_bars"], 1)
    slip = consensus.integer(execution["slippage_bps"], 0, 9999)
    participation = consensus.integer(execution["participation_bps"], 1, 10_000)
    buy_lots = consensus.integer(execution["buy_lots"], 1)
    scale = consensus.integer(cfg["quote_scale"], 0, 18)
    lot = Fraction(archive.decimal_text(cfg["market"]["lot_size"], positive=True))
    tick = Fraction(archive.decimal_text(cfg["market"]["price_tick"], positive=True))
    units = lot * 10**scale
    tick_atoms = tick * units
    require(tick_atoms.denominator == 1, "nonintegral_execution_tick")
    bars = cfg["bars"]
    warmup = consensus.integer(cfg["warmup_bars"], 1)
    count = (end - start + 1) // step
    require(len(bars) == warmup + count, "execution_audit_bar_count")
    require(len(attempts) <= count, "execution_audit_attempt_count")
    held = fills = partial = expired = slippage_atoms = 0
    previous_due = start - 1
    for item in attempts:
        side = item["side"]
        require(side in ("Buy", "Sell"), "invalid_execution_side")
        signal = consensus.integer(item["signal_ms"], start, end)
        require(
            (signal - start + 1) % step == 0 and signal > previous_due,
            "overlapping_or_misaligned_intent",
        )
        due = signal + 1 + (delay - 1) * step
        previous_due = due
        requested = consensus.integer(item["requested_lots"], 1)
        filled = consensus.integer(item["filled_lots"], 0, requested)
        require(
            (side == "Buy" and held == 0 and requested == buy_lots)
            or (side == "Sell" and held > 0 and requested == held),
            "execution_intent_quantity_mismatch",
        )
        status = item["status"]
        if due > end:
            require(
                item["execution_ms"] is None and status == "expired" and filled == 0,
                "invalid_expired_intent",
            )
            expired += 1
            continue
        require(item["execution_ms"] == due, "execution_delay_mismatch")
        index = warmup + (due - start) // step
        bar, preceding = bars[index], bars[index - 1]
        require(
            bar["open_ms"] == due and preceding["open_ms"] == due - step,
            "execution_source_time_mismatch",
        )
        if not filled:
            require(
                status in ("invalid_terms", "risk_or_balance_rejected", "no_liquidity"),
                "unexpected_nonfill_status",
            )
            if status == "no_liquidity":
                volume = Fraction(archive.decimal_text(preceding["volume"])) / lot
                require(
                    volume.denominator == 1 and int(volume) * participation // 10_000 == 0,
                    "unexpected_no_liquidity",
                )
            continue
        volume = Fraction(archive.decimal_text(preceding["volume"])) / lot
        require(volume.denominator == 1, "off_grid_execution_volume")
        capacity = int(volume) * participation // 10_000
        require(filled == min(requested, capacity), "execution_volume_mismatch")
        opening = Fraction(archive.decimal_text(bar["open"], positive=True))
        require(opening % tick == 0, "off_grid_execution_open")
        factor = 10_000 + slip if side == "Buy" else 10_000 - slip
        ticks = opening * factor / (tick * 10_000)
        rounded = ticks.numerator // ticks.denominator
        if side == "Buy" and ticks.denominator != 1:
            rounded += 1
        expected_price = int(tick_atoms) * rounded
        price = consensus.integer(item["fill_price_atoms_per_lot"], 1)
        require(price == expected_price, "execution_price_mismatch")
        require(
            status == ("filled" if filled == requested else "partial_then_canceled"),
            "execution_fill_status_mismatch",
        )
        opening_atoms = int(opening * units)
        adverse = price - opening_atoms if side == "Buy" else opening_atoms - price
        require(adverse >= 0, "invalid_adverse_slippage")
        slippage_atoms += filled * adverse
        held += filled if side == "Buy" else -filled
        fills += 1
        partial += int(filled < requested)
    return {
        "audited_attempts": len(attempts),
        "audited_fills": fills,
        "partial_fills": partial,
        "expired_intents": expired,
        "modeled_adverse_slippage_atoms": slippage_atoms,
        "reconstructed_remaining_lots": held,
        "actual_market_impact_verified": False,
        "signal_generation_recomputed": False,
        "risk_decisions_recomputed": False,
    }


def compare_profiles(profiles):
    require(set(profiles) == set(consensus.COSTS), "wrong_cost_profiles")
    baseline = profiles["baseline"]["results"]
    stress = profiles["stress"]["results"]
    expected = [candidate["id"] for candidate in consensus.CANDIDATES]
    require(
        [row["id"] for row in baseline] == [row["id"] for row in stress] == expected,
        "wrong_comparison_candidates",
    )
    rows = []
    for left, right in zip(baseline, stress):
        initial = left["initial_cash_atoms"]
        require(initial == right["initial_cash_atoms"], "wrong_comparison_initial_cash")
        difference = right["final_marked_equity_atoms"] - left["final_marked_equity_atoms"]
        rows.append(
            {
                "id": left["id"],
                "both_profiles_positive_marked_pnl": all(
                    row["final_marked_equity_atoms"] > initial for row in (left, right)
                ),
                "stress_minus_baseline_marked_equity_atoms": difference,
                "stress_minus_baseline_marked_return_bps": signed_bps(difference, initial),
                "stress_minus_baseline_fees_atoms": right["fees_atoms"] - left["fees_atoms"],
                "stress_minus_baseline_fill_count": right["fills"] - left["fills"],
                "same_execution_path_proven": False,
                "causal_cost_attribution_proven": False,
            }
        )
    return rows


def summarize(report, envelope, *, include_reference=False):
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
    start = (
        history.midnight(consensus.START) + (consensus.WARMUP + consensus.TRAIN) * consensus.STEP
    )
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
    marks = closing_marks(cfg)
    require(len(marks) == count, "wrong_mark_count")
    reference = report.get("fixed_entry_reference")
    require((reference is not None) is include_reference, "unexpected_reference_scope")
    results = list(replay["results"])
    if include_reference:
        require(
            reference["id"] == REFERENCE_ID
            and all(row["id"].lower() != REFERENCE_ID for row in results)
            and reference["buy_signals"] == 1
            and reference["sell_signals"] == 0
            and reference["realized_pnl_atoms"] == 0
            and len(reference["attempts"]) <= 1,
            "invalid_fixed_entry_reference",
        )
        for attempt in reference["attempts"]:
            require(
                attempt["side"] == "Buy" and attempt["signal_ms"] == start + consensus.STEP - 1,
                "invalid_reference_signal",
            )
        results.append(reference)
    rows = []
    for row in results:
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
        accounting = fill_accounting(
            row["attempts"],
            initial,
            start=start,
            end=end,
            step=consensus.STEP,
            fee_bps=cfg["execution"]["fee_bps"],
            marks=marks,
            curve=curve,
        )
        require(
            accounting["fees_atoms"] == metrics["fees_atoms"]
            and accounting["fills"] == metrics["fills"]
            and accounting["reconstructed_cash_atoms"] == cash
            and accounting["reconstructed_remaining_lots"] == lots
            and accounting["reconstructed_realized_pnl_atoms"] == realized
            and accounting["reconstructed_unrealized_pnl_atoms"] == unrealized,
            "continuous_attempt_totals",
        )
        execution = audit_execution(cfg, row["attempts"], start=start, end=end, step=consensus.STEP)
        require(
            execution["audited_fills"] == metrics["fills"]
            and execution["reconstructed_remaining_lots"] == lots,
            "execution_audit_account_mismatch",
        )
        path = path_diagnostics(curve, initial, count // 4)
        require(
            path["close_only_max_drawdown_bps"] <= metrics["drawdown_bps"]
            and sum(block["marked_pnl_atoms"] for block in path["blocks"]) == equity - initial,
            "continuous_path_mismatch",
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
                "fill_accounting": accounting,
                "execution_audit": execution,
                "modeled_fee_and_slippage_atoms": (
                    metrics["fees_atoms"] + execution["modeled_adverse_slippage_atoms"]
                ),
                "path_diagnostics": path,
                "marked_pnl_plus_reported_fees_atoms": equity - initial + metrics["fees_atoms"],
                "fee_addback_is_counterfactual_return": False,
            }
        )
    return rows


def reference_comparison(rows, reference, requested_lots):
    """Same account and requested size; different holding/exposure durations."""
    require(reference["id"] == REFERENCE_ID, "wrong_reference_id")
    requested_lots = consensus.integer(requested_lots, 1)
    lots = consensus.integer(reference["remaining_lots"], 0, requested_lots)
    initial = consensus.integer(reference["initial_cash_atoms"], 1)
    require(reference["fills"] == int(lots > 0), "wrong_reference_fill_count")
    complete = lots == requested_lots
    status = "full_fill" if complete else "partial_fill" if lots else "no_fill"
    comparisons = []
    for row in rows:
        require(row["initial_cash_atoms"] == initial, "reference_cash_mismatch")
        cash_delta = row["final_marked_equity_atoms"] - initial
        delta = row["final_marked_equity_atoms"] - reference["final_marked_equity_atoms"]
        comparisons.append(
            {
                "id": row["id"],
                "marked_pnl_vs_cash_atoms": cash_delta,
                "marked_return_vs_cash_bps": signed_bps(cash_delta, initial),
                "marked_pnl_vs_reference_atoms": delta if complete else None,
                "marked_return_vs_reference_bps": signed_bps(delta, initial) if complete else None,
                "sampled_drawdown_delta_bps": (
                    row["drawdown_bps"] - reference["drawdown_bps"] if complete else None
                ),
                "both_references_outperformed": complete and cash_delta > 0 and delta > 0,
            }
        )
    return {
        "method": "fixed_first_evaluation_close_entry_v1",
        "reference_status": status,
        "requested_lots": requested_lots,
        "actual_reference_lots": lots,
        "same_risk_and_execution_rules": True,
        "equal_time_in_market": False,
        "risk_adjusted_alpha_proven": False,
        "selection_uses_reference": False,
        "terminal_liquidation_performed": False,
        "candidates": comparisons,
    }


def invoke(binary, envelope, path):
    study.publish(path, envelope)
    result = subprocess.run(
        [
            str(binary),
            "paper-continuous-research",
            "--input",
            str(path),
            "--include-fixed-entry-reference",
        ],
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
            "fixed_entry_reference": "fixed_first_evaluation_close_entry_v1",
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
            rows = summarize(report, envelope, include_reference=True)
            candidates, reference = rows[:-1], rows[-1]
            history.write_new(output / f"{name}-continuous.json", content)
            profiles[name] = {
                "report_sha256": history.sha256(content),
                "results": candidates,
                "fixed_entry_reference": reference,
                "reference_comparison": reference_comparison(
                    candidates, reference, envelope["scenario"]["execution"]["buy_lots"]
                ),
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
            "paired_cost_comparison": compare_profiles(profiles),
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
