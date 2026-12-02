"""One bounded, reproducible actual-public-data PAPER research trial.

The dates and modeled assumptions are intentionally fixed, not trade advice.
Only public historical file download and local offline Rust research are used.
"""

import argparse
import copy
import json
import os
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive

SYMBOL = "BTCUSDT"
INTERVAL = "1h"
START = date(2024, 12, 19)
DEVELOPMENT_DAYS = 13
HOLDOUT_DAY = START + timedelta(days=DEVELOPMENT_DAYS)
# Chronological nonoverlapping windows selected without optimizing their results.
STUDY_STARTS = tuple(START + timedelta(days=14 * i) for i in range(3))
# Three later, disjoint 28-day windows. Chosen chronologically, not by P&L.
EXTENDED_STARTS = tuple(date(2025, 1, 30) + timedelta(days=28 * i) for i in range(3))
EXTENDED_DEVELOPMENT_DAYS = 21
EXTENDED_HOLDOUT_DAYS = 7
TRAIN_BARS = 120
TEST_BARS = 24
MAX_OUTPUT = 4 * 1024 * 1024
PRICE_CONTEXT_METHOD = "holdout_open_to_close_gross_price_v1"

# Fixed artificial research grid and costs, not historical broker filters.
# Quote scale 10 represents a 0.01 quote tick times 1e-8 BTC exactly.
TEMPLATE = {
    "version": 1,
    "account": {
        "quote_asset": "USDT",
        "initial_cash": 10_000_000_000_000,
        "max_order_cost": 2_500_000_000_000,
        "max_asset_cost": 2_500_000_000_000,
        "max_assets": 1,
        "max_realized_loss": 1_000_000_000_000,
    },
    "risk": {
        "max_daily_loss_bps": 500,
        "max_drawdown_bps": 1000,
        "max_total_exposure_bps": 2500,
        "max_asset_exposure_bps": 2500,
        "max_mark_age_ms": 60_000,
    },
    "quote_scale": 10,
    "market": {
        "base_asset": "BTC",
        "lot_size": "0.00000001",
        "price_tick": "0.01",
        "min_quantity": "0.00001",
        "max_quantity": None,
        "min_price": None,
        "max_price": None,
        "min_notional": "5",
        "max_notional": None,
    },
    "timeframe": INTERVAL,
    "warmup_bars": 24,
    "execution": {
        "buy_lots": 100_000,
        "delay_bars": 1,
        "fee_bps": 10,
        "slippage_bps": 5,
        "participation_bps": 100,
        "style": {"kind": "market"},
    },
    "strategies": [
        {"id": "ma-5-20", "strategy": {"kind": "ma_cross", "fast": 5, "slow": 20}},
        {
            "id": "rsi-14",
            "strategy": {"kind": "rsi", "period": 14, "oversold": 30, "overbought": 70},
        },
    ],
    "bars": [],
}


def require(condition, reason):
    if not condition:
        raise archive.ArchiveError(reason)


def publish(path, value):
    raw = archive.canonical(value).encode("ascii")
    history.write_new(path, raw)
    return history.sha256(raw)


def run_research(binary, command, args, directory):
    require(
        command in ("paper-walk-forward", "paper-holdout-plan", "paper-holdout-evaluate"),
        "unsupported_research_command",
    )
    try:
        result = subprocess.run(
            [str(binary), command, *args],
            cwd=directory,
            env={},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise archive.ArchiveError("research_cli_timeout") from None
    require(result.returncode == 0, "research_cli_refused")
    require(0 < len(result.stdout) <= MAX_OUTPUT, "research_report_size")
    value = json.loads(result.stdout, object_pairs_hook=archive.unique_object)
    require(isinstance(value, dict), "invalid_research_report")
    require(value.get("live_orders_enabled") is False, "invalid_research_execution_flag")
    return value, result.stdout


def collect_day(
    day, raw_dir, receipt_dir, *, downloader, cross_check=False, interval=INTERVAL, symbol=SYMBOL
):
    candidate = raw_dir / f"capture-{day.isoformat()}"
    receipt = downloader(symbol, interval, day, candidate, cross_check_rest=cross_check)
    name = history.filename(symbol, interval, day)
    require(
        receipt["filename"] == name
        and receipt["date"] == day.isoformat()
        and receipt["bars"] == history.DAY_MS // archive.INTERVALS[interval]
        and receipt["live_orders_enabled"] is False
        and receipt["rest_same_provider_cross_checked"] is cross_check,
        "unexpected_download_receipt",
    )
    # Move only the already verified file into the private manifest directory.
    (candidate / name).rename(raw_dir / name)
    publish(receipt_dir / f"{day.isoformat()}.json", receipt)
    return {"date": day.isoformat(), "sha256": receipt["sha256"]}


def research_template(cost_stress=False):
    """Return a fresh template with a fixed, illustrative cost profile."""
    require(type(cost_stress) is bool, "invalid_cost_profile")
    template = copy.deepcopy(TEMPLATE)
    if cost_stress:
        template["execution"]["fee_bps"] = 20
        template["execution"]["slippage_bps"] = 10
    return template


def export_envelope(
    output, raw_dir, days, label, *, start=START, template=None, interval=INTERVAL, symbol=SYMBOL
):
    template = TEMPLATE if template is None else template
    manifest = output / f"{label}-manifest.json"
    head = publish(
        manifest,
        {"version": 1, "symbol": symbol, "interval": interval, "days": days},
    )
    return (
        history.export_research(
            manifest,
            head,
            raw_dir,
            template,
            start_open_ms=history.midnight(start),
            count=len(days) * (history.DAY_MS // archive.INTERVALS[interval]),
        ),
        head,
    )


def holdout_price_context(envelope, start_ms, bars_count, *, interval=INTERVAL):
    """Describe the reserved market window, not an executable benchmark."""
    step = archive.INTERVALS[interval]
    require(type(bars_count) is int and 2 <= bars_count <= 240, "invalid_context_count")
    require(
        type(start_ms) is int and start_ms > 0 and start_ms % step == 0, "invalid_context_start"
    )
    bars = envelope["scenario"]["bars"][-bars_count:]
    require(len(bars) == bars_count, "incomplete_context_window")
    opening = None
    peak = None
    worst = Fraction(0)
    for index, bar in enumerate(bars):
        stamp = start_ms + index * step
        require(bar["open_ms"] == stamp, "context_window_mismatch")
        row = archive.validated_bar(
            (
                bar["open_ms"],
                stamp + step - 1,
                bar["open"],
                bar["high"],
                bar["low"],
                bar["close"],
                bar["volume"],
            ),
            step,
        )
        close = Fraction(row[5])
        if opening is None:
            opening = Fraction(row[2])
            peak = opening
        peak = max(peak, close)
        worst = max(worst, (peak - close) / peak)
    change = (close - opening) / opening
    regime = "range"
    if change >= Fraction(1, 100):
        regime = "rising"
    elif change <= Fraction(-1, 100):
        regime = "falling"
    return {
        "method": PRICE_CONTEXT_METHOD,
        "bars": bars_count,
        "start_open_ms": start_ms,
        "end_close_ms": start_ms + bars_count * step - 1,
        "opening_price": archive.decimal_text(bars[0]["open"], positive=True),
        "closing_price": archive.decimal_text(bars[-1]["close"], positive=True),
        "gross_price_return_bps": int(change * 10_000),
        "sampled_price_drawdown_bps": int(worst * 10_000),
        "regime": regime,
        "cash_reference_return_bps": 0,
        "costs_included": False,
        "executable_benchmark": False,
    }


def trial(
    binary,
    output,
    *,
    downloader=history.download_day,
    runner=run_research,
    start=START,
    extended=False,
    cost_stress=False,
):
    require(type(extended) is bool, "invalid_study_profile")
    template = research_template(cost_stress)
    starts = EXTENDED_STARTS if extended else STUDY_STARTS
    require(start in starts, "unsupported_study_window")
    development_days = EXTENDED_DEVELOPMENT_DAYS if extended else DEVELOPMENT_DAYS
    holdout_days = EXTENDED_HOLDOUT_DAYS if extended else 1
    holdout_bars = holdout_days * 24
    holdout_day = start + timedelta(days=development_days)
    holdout_end = history.midnight(holdout_day + timedelta(days=holdout_days)) - 1
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_research_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    output.mkdir(mode=0o700)
    receipts = output / "receipts"
    receipts.mkdir(mode=0o700)
    template_sha256 = publish(output / "template.json", template)
    with tempfile.TemporaryDirectory(prefix="public-paper-study-") as temporary:
        root = Path(temporary)
        raw_dir = root / "raw"
        raw_dir.mkdir(mode=0o700)
        days = [
            collect_day(start + timedelta(days=index), raw_dir, receipts, downloader=downloader)
            for index in range(development_days)
        ]
        development, development_head = export_envelope(
            output, raw_dir, days, "development", start=start, template=template
        )
        dev_path = root / "development.json"
        publish(dev_path, development)
        selection_args = [
            "--train-bars",
            str(TRAIN_BARS),
            "--min-train-fills",
            "1",
            "--max-train-drawdown-bps",
            "1000",
        ]
        plan, plan_bytes = runner(
            binary,
            "paper-holdout-plan",
            ["--input", str(dev_path), "--holdout-bars", str(holdout_bars), *selection_args],
            root,
        )
        require(
            plan["mode"] == "offline_paper_holdout_plan"
            and plan["source"] == history.SOURCE
            and plan["development_bar_count"] == development_days * 24
            and plan["holdout_start_ms"] == history.midnight(holdout_day)
            and plan["holdout_end_ms"] == holdout_end,
            "unexpected_holdout_plan",
        )
        plan_path = output / "holdout-plan.json"
        history.write_new(plan_path, plan_bytes)
        plan_sha256 = history.sha256(plan_bytes)
        # Emit the exact digest BEFORE requesting the reserved day's data.
        # This is local/CI evidence, not proof nobody previously viewed the day.
        print(f"Frozen plan SHA-256: {plan_sha256}", flush=True)
        walk, _ = runner(
            binary,
            "paper-walk-forward",
            [
                "--input",
                str(dev_path),
                "--archive-input",
                "--test-bars",
                str(TEST_BARS),
                *selection_args,
            ],
            root,
        )
        require(
            walk["mode"] == "offline_paper_archive_research"
            and walk["source"] == history.SOURCE
            and walk["input_bar_count"] == development_days * 24,
            "unexpected_development_report",
        )
        # The selected holdout candidate and its boundaries are fixed.
        # Every reserved day is requested only after the plan is frozen.
        for index in range(holdout_days):
            days.append(
                collect_day(
                    holdout_day + timedelta(days=index),
                    raw_dir,
                    receipts,
                    downloader=downloader,
                    cross_check=True,
                )
            )
        full, full_head = export_envelope(
            output, raw_dir, days, "full", start=start, template=template
        )
        full_path = root / "full.json"
        publish(full_path, full)
        holdout, _ = runner(
            binary,
            "paper-holdout-evaluate",
            [
                "--input",
                str(full_path),
                "--plan",
                str(plan_path),
                "--expected-plan-sha256",
                plan_sha256,
            ],
            root,
        )
        require(
            holdout["mode"] == "offline_paper_final_holdout"
            and holdout["selected_strategy"] == plan["selected_strategy"]
            and holdout["holdout_start_ms"] == plan["holdout_start_ms"]
            and holdout["holdout_end_ms"] == plan["holdout_end_ms"],
            "unexpected_holdout_report",
        )
        market_context = holdout_price_context(full, history.midnight(holdout_day), holdout_bars)
        research = walk["research"]
        tested = holdout["holdout_result"]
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
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "development_days": development_days,
            "development_bars": development_days * 24,
            "holdout_date": holdout_day.isoformat(),
            "holdout_bars": holdout_bars,
            "total_bars": len(days) * 24,
            "template_sha256": template_sha256,
            "market_context": market_context,
            "cost_profile": "doubled_cost" if cost_stress else "baseline",
            "development_manifest_sha256": development_head,
            "full_manifest_sha256": full_head,
            "plan_file_sha256": plan_sha256,
            "development_research_sha256": walk["research_sha256"],
            "holdout_evaluation_sha256": holdout["evaluation_sha256"],
            "development": {
                "evaluated_folds": research["evaluated_folds"],
                "skipped_folds": research["skipped_folds"],
                "positive_test_folds": research["positive_test_folds"],
                "mean_test_return_bps": research["mean_test_return_bps"],
                "worst_test_drawdown_bps": research["worst_test_drawdown_bps"],
            },
            "holdout": (
                None
                if tested is None
                else {
                    "strategy": tested["id"],
                    "return_bps": tested["return_bps"],
                    "max_sampled_drawdown_bps": tested["max_sampled_drawdown_bps"],
                    "fills": tested["fills"],
                    "fees_atoms": tested["fees_atoms"],
                    "quote_scale": template["quote_scale"],
                    "buys_halted": tested["buys_halted"],
                }
            ),
        }
        if extended:
            summary["holdout_days"] = holdout_days
        publish(output / "summary.json", summary)
        history.sync_directory(receipts)
        history.sync_directory(output)
        history.sync_directory(output.parent)
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = trial(args.binary, args.output)
        print(archive.canonical(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        parser.exit(2, "Public research trial refused; inspect retained evidence locally.\n")


if __name__ == "__main__":
    raise SystemExit(main())
