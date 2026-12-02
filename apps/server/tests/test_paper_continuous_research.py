"""Continuous-account paper report validation; no market requests."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import paper_continuous_research as continuous

C = continuous.consensus


def fixture():
    cfg = C.template()
    start = continuous.history.midnight(C.START)
    cfg["bars"] = [
        {
            "open_ms": start + i * C.STEP,
            "open": "0.98",
            "close": "1.50",
            "volume": "0.000001",
        }
        for i in range(C.DEV_BARS)
    ]
    original = {
        "version": 1,
        "source": continuous.history.SOURCE,
        "source_id": "a" * 64,
        "archive_head_sha256": "b" * 64,
        "range_end_sha256": "c" * 64,
        "scenario": cfg,
    }
    envelope = continuous.continuous_input(original, "baseline")
    start += (C.WARMUP + C.TRAIN) * C.STEP
    count = C.FOLDS * C.TEST
    initial = cfg["account"]["initial_cash"]
    rows = []
    for item in cfg["strategies"]:
        rows.append(
            {
                "id": item["id"],
                "initial_cash_atoms": initial,
                "final_cash_atoms": initial,
                "final_equity_atoms": initial,
                "realized_pnl_atoms": 0,
                "unrealized_pnl_atoms": 0,
                "remaining_lots": 0,
                "return_bps": 0,
                "fills": 0,
                "fees_atoms": 0,
                "max_sampled_drawdown_bps": 0,
                "buys_halted": False,
                "attempts": [],
                "equity_curve": [
                    {
                        "at_ms": start + (i + 1) * C.STEP - 1,
                        "equity_atoms": initial,
                        "drawdown_bps": 0,
                    }
                    for i in range(count)
                ],
            }
        )
    report = {
        **{
            k: original[k]
            for k in ("source", "source_id", "archive_head_sha256", "range_end_sha256")
        },
        "mode": "offline_paper_continuous_research",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "input_bar_count": len(envelope["scenario"]["bars"]),
        "replay": {
            "mode": "offline_paper_replay",
            "base_asset": "BTC",
            "quote_asset": "USDT",
            "quote_scale": cfg["quote_scale"],
            "warmup_bars": C.WARMUP,
            "evaluation_start_ms": start,
            "evaluation_end_ms": start + count * C.STEP - 1,
            "results": rows,
        },
    }
    return original, envelope, report


class ContinuousTests(unittest.TestCase):
    def test_reference_is_separate_and_incomplete_fill_cannot_prove_outperformance(self):
        _, envelope, report = fixture()
        reference = copy.deepcopy(report["replay"]["results"][0])
        reference.update(
            id=continuous.REFERENCE_ID,
            buy_signals=1,
            sell_signals=0,
        )
        report["fixed_entry_reference"] = reference
        with self.assertRaisesRegex(ValueError, "unexpected_reference_scope"):
            continuous.summarize(report, envelope)
        rows = continuous.summarize(report, envelope, include_reference=True)
        self.assertEqual(len(rows), 7)
        result = continuous.reference_comparison(
            rows[:-1], rows[-1], envelope["scenario"]["execution"]["buy_lots"]
        )
        self.assertEqual(result["reference_status"], "no_fill")
        self.assertTrue(
            all(row["marked_return_vs_reference_bps"] is None for row in result["candidates"])
        )
        self.assertFalse(any(row["both_references_outperformed"] for row in result["candidates"]))

    def test_full_reference_uses_exact_equity_difference_and_keeps_risk_descriptive(self):
        _, envelope, report = fixture()
        rows = continuous.summarize(report, envelope)
        initial = rows[0]["initial_cash_atoms"]
        ref = {
            **rows[0],
            "id": continuous.REFERENCE_ID,
            "remaining_lots": 100,
            "fills": 1,
            "final_marked_equity_atoms": initial - initial // 100,
            "drawdown_bps": 110,
        }
        rows[0]["final_marked_equity_atoms"] += initial // 200
        comparison = continuous.reference_comparison(rows, ref, 100)
        first = comparison["candidates"][0]
        self.assertEqual(comparison["reference_status"], "full_fill")
        self.assertEqual(first["marked_return_vs_cash_bps"], 50)
        self.assertEqual(first["marked_return_vs_reference_bps"], 150)
        self.assertTrue(first["both_references_outperformed"])
        self.assertFalse(comparison["risk_adjusted_alpha_proven"])
        self.assertFalse(comparison["selection_uses_reference"])
        self.assertEqual(
            continuous.reference_comparison(rows, ref, 101)["reference_status"], "partial_fill"
        )

    def test_reference_rejects_sell_signal_or_changed_first_signal(self):
        _, envelope, report = fixture()
        row = copy.deepcopy(report["replay"]["results"][0])
        row.update(id=continuous.REFERENCE_ID, buy_signals=1, sell_signals=1)
        report["fixed_entry_reference"] = row
        with self.assertRaisesRegex(ValueError, "invalid_fixed_entry_reference"):
            continuous.summarize(report, envelope, include_reference=True)
        row["sell_signals"] = 0
        row["attempts"] = [
            {
                "side": "Buy",
                "signal_ms": report["replay"]["evaluation_start_ms"] + 2 * C.STEP - 1,
            }
        ]
        with self.assertRaisesRegex(ValueError, "invalid_reference_signal"):
            continuous.summarize(report, envelope, include_reference=True)

    def test_fixed_union_of_test_folds_and_unchanged_source(self):
        original, envelope, report = fixture()
        initial = copy.deepcopy(original)
        stress = continuous.continuous_input(original, "stress")
        self.assertEqual(original, initial)
        self.assertEqual(stress["scenario"]["execution"]["fee_bps"], 20)
        self.assertEqual(stress["scenario"]["bars"], envelope["scenario"]["bars"])
        self.assertEqual(len(envelope["scenario"]["bars"]), C.WARMUP + C.FOLDS * C.TEST)
        self.assertEqual(len(continuous.summarize(report, envelope)), 6)

    def test_marked_position_is_not_claimed_as_liquidated_profit(self):
        _, envelope, report = fixture()
        row = report["replay"]["results"][0]
        initial = row["initial_cash_atoms"]
        row.update(
            final_cash_atoms=initial - 100,
            final_equity_atoms=initial + 50,
            remaining_lots=1,
            unrealized_pnl_atoms=50,
            fills=1,
            fees_atoms=1,
            attempts=[
                {
                    "side": "Buy",
                    "signal_ms": report["replay"]["evaluation_start_ms"] + C.STEP - 1,
                    "execution_ms": report["replay"]["evaluation_start_ms"] + C.STEP,
                    "requested_lots": C.study.TEMPLATE["execution"]["buy_lots"],
                    "filled_lots": 1,
                    "fill_price_atoms_per_lot": 99,
                    "fee_atoms": 1,
                    "status": "partial_then_canceled",
                }
            ],
        )
        for point in row["equity_curve"][1:]:
            point["equity_atoms"] = initial + 50
        result = continuous.summarize(report, envelope)[0]
        self.assertEqual(result["position_value_atoms_at_last_mark"], 150)
        self.assertFalse(result["terminal_liquidation_performed"])
        self.assertEqual(result["fill_accounting"]["reconstructed_cost_basis_atoms"], 100)
        self.assertEqual(result["fill_accounting"]["reconstructed_unrealized_pnl_atoms"], 50)
        self.assertEqual(result["fill_accounting"]["audited_close_count"], C.FOLDS * C.TEST)
        self.assertEqual(result["execution_audit"]["audited_fills"], 1)
        self.assertEqual(result["modeled_fee_and_slippage_atoms"], 2)

    def test_continuous_path_carries_losses_and_recovery_across_blocks(self):
        curve = [{"equity_atoms": value} for value in (110, 90, 95, 110, 120, 105, 100, 120)]
        result = continuous.path_diagnostics(curve, 100, 2)
        self.assertEqual(result["close_only_max_drawdown_bps"], 1818)
        self.assertEqual(result["longest_below_peak_streak_bars"], 2)
        self.assertEqual(result["ending_below_peak_streak_bars"], 0)
        self.assertEqual(result["below_initial_cash_closes"], 2)
        self.assertEqual(result["below_prior_peak_closes"], 4)
        self.assertEqual([row["marked_pnl_atoms"] for row in result["blocks"]], [-10, 20, -5, 15])
        self.assertEqual(result["positive_blocks"], 2)
        self.assertEqual(result["negative_blocks"], 2)
        self.assertEqual(sum(row["marked_pnl_atoms"] for row in result["blocks"]), 20)

    def test_fill_cash_lot_and_cost_accounting_is_exact(self):
        buy = {
            "side": "Buy",
            "signal_ms": 99,
            "execution_ms": 100,
            "requested_lots": 2,
            "filled_lots": 2,
            "fill_price_atoms_per_lot": 100,
            "fee_atoms": 2,
        }
        sell = {
            **buy,
            "side": "Sell",
            "signal_ms": 109,
            "execution_ms": 110,
            "filled_lots": 1,
            "fill_price_atoms_per_lot": 120,
            "fee_atoms": 2,
        }
        result = continuous.fill_accounting(
            [buy, sell], 1000, start=90, end=129, step=10, fee_bps=100
        )
        self.assertEqual(result["reconstructed_cash_atoms"], 916)
        self.assertEqual(result["reconstructed_remaining_lots"], 1)
        self.assertEqual(result["gross_turnover_atoms"], 320)
        self.assertEqual(result["fees_atoms"], 4)
        self.assertEqual(result["reconstructed_cost_basis_atoms"], 101)
        self.assertEqual(result["reconstructed_realized_pnl_atoms"], 17)
        for update in (
            {"filled_lots": 3},
            {"execution_ms": 100},
            {"fill_price_atoms_per_lot": None},
            {"filled_lots": 0},
            {"fee_atoms": 1},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                continuous.fill_accounting(
                    [buy, {**sell, **update}], 1000, start=90, end=129, step=10, fee_bps=100
                )

    def test_paired_comparison_keeps_cost_effects_descriptive(self):
        _, envelope, report = fixture()
        rows = continuous.summarize(report, envelope)
        doubled = copy.deepcopy(rows)
        doubled[0]["final_marked_equity_atoms"] -= 100
        doubled[0]["fees_atoms"] = 10
        comparison = continuous.compare_profiles(
            {"baseline": {"results": rows}, "stress": {"results": doubled}}
        )
        self.assertEqual(comparison[0]["stress_minus_baseline_marked_equity_atoms"], -100)
        self.assertEqual(comparison[0]["stress_minus_baseline_fees_atoms"], 10)
        self.assertFalse(comparison[0]["both_profiles_positive_marked_pnl"])
        self.assertFalse(comparison[0]["causal_cost_attribution_proven"])

    def test_rejects_off_grid_close_and_inconsistent_intermediate_equity(self):
        _, envelope, report = fixture()
        envelope["scenario"]["bars"][-1]["close"] = "1.505"
        with self.assertRaisesRegex(ValueError, "off_grid_mark"):
            continuous.summarize(report, envelope)
        _, envelope, report = fixture()
        report["replay"]["results"][0]["equity_curve"][3]["equity_atoms"] += 1
        with self.assertRaisesRegex(ValueError, "reconstructed_marked_equity_mismatch"):
            continuous.summarize(report, envelope)

    def test_rejects_offsetting_realized_and_unrealized_errors(self):
        _, envelope, report = fixture()
        row = report["replay"]["results"][0]
        initial = row["initial_cash_atoms"]
        start = report["replay"]["evaluation_start_ms"]
        row.update(
            final_cash_atoms=initial - 100,
            final_equity_atoms=initial + 50,
            remaining_lots=1,
            realized_pnl_atoms=1,
            unrealized_pnl_atoms=49,
            fills=1,
            fees_atoms=1,
            attempts=[
                {
                    "side": "Buy",
                    "signal_ms": start + C.STEP - 1,
                    "execution_ms": start + C.STEP,
                    "requested_lots": 1,
                    "filled_lots": 1,
                    "fill_price_atoms_per_lot": 99,
                    "fee_atoms": 1,
                }
            ],
        )
        for point in row["equity_curve"][1:]:
            point["equity_atoms"] = initial + 50
        with self.assertRaisesRegex(ValueError, "continuous_attempt_totals"):
            continuous.summarize(report, envelope)

    def test_market_fill_audit_uses_only_preceding_volume_and_delayed_open(self):
        _, envelope, report = fixture()
        cfg = envelope["scenario"]
        start = report["replay"]["evaluation_start_ms"]
        end = report["replay"]["evaluation_end_ms"]
        attempt = {
            "side": "Buy",
            "signal_ms": start + C.STEP - 1,
            "execution_ms": start + C.STEP,
            "requested_lots": cfg["execution"]["buy_lots"],
            "filled_lots": 1,
            "fill_price_atoms_per_lot": 99,
            "status": "partial_then_canceled",
        }

        def audit(attempts):
            return continuous.audit_execution(cfg, attempts, start=start, end=end, step=C.STEP)

        cfg["bars"][cfg["warmup_bars"] + 1]["volume"] = "0"
        result = audit([attempt])
        self.assertEqual(result["audited_fills"], 1)
        self.assertEqual(result["modeled_adverse_slippage_atoms"], 1)
        for changes in (
            {"execution_ms": start + 2 * C.STEP},
            {"fill_price_atoms_per_lot": 98},
            {"filled_lots": 2},
            {"status": "filled"},
            {"requested_lots": 1},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                audit([{**attempt, **changes}])
        cfg["bars"][cfg["warmup_bars"]]["volume"] = "0"
        with self.assertRaisesRegex(ValueError, "execution_volume_mismatch"):
            audit([attempt])

    def test_expired_intent_is_not_a_fill_or_an_order_after_end(self):
        _, envelope, report = fixture()
        cfg = envelope["scenario"]
        start = report["replay"]["evaluation_start_ms"]
        end = report["replay"]["evaluation_end_ms"]
        attempt = {
            "side": "Buy",
            "signal_ms": end,
            "execution_ms": None,
            "requested_lots": cfg["execution"]["buy_lots"],
            "filled_lots": 0,
            "status": "expired",
        }
        result = continuous.audit_execution(cfg, [attempt], start=start, end=end, step=C.STEP)
        self.assertEqual(result["expired_intents"], 1)
        self.assertEqual(result["audited_fills"], 0)
        attempt["signal_ms"] -= C.STEP
        with self.assertRaises(ValueError):
            continuous.audit_execution(cfg, [attempt], start=start, end=end, step=C.STEP)

    def test_wrong_provenance_or_execution_flags_refuse(self):
        for field, value in (("safe_to_submit", True), ("archive_head_sha256", "f" * 64)):
            _, envelope, report = fixture()
            report[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                continuous.summarize(report, envelope)

    def test_rejects_wrong_equity_curve_or_attempt_totals(self):
        for change in ("curve", "equity", "fills"):
            _, envelope, report = fixture()
            row = report["replay"]["results"][0]
            if change == "curve":
                row["equity_curve"][-1]["at_ms"] += 1
            elif change == "equity":
                row["realized_pnl_atoms"] += 1
            else:
                row["attempts"] = [
                    {
                        "side": "Buy",
                        "signal_ms": report["replay"]["evaluation_start_ms"] + C.STEP - 1,
                        "execution_ms": report["replay"]["evaluation_start_ms"] + C.STEP,
                        "requested_lots": 1,
                        "filled_lots": 1,
                        "fill_price_atoms_per_lot": 99,
                        "fee_atoms": 1,
                    }
                ]
            with self.subTest(change=change), self.assertRaises(ValueError):
                continuous.summarize(report, envelope)


if __name__ == "__main__":
    unittest.main()
