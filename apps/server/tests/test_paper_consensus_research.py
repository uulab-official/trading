"""Fixed research selection regressions, entirely offline."""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import paper_consensus_research as research


def report(returns, experiment=research.HOURLY):
    candidate = research.CANDIDATES[0]["id"]
    initial = research.study.TEMPLATE["account"]["initial_cash"]
    first = (
        research.history.midnight(experiment.start)
        + (experiment.warmup + experiment.train) * experiment.step
    )
    folds = []
    evaluated = [x for x in returns if x is not None]
    for i, bps in enumerate(returns):
        start = first + i * experiment.test * experiment.step
        result = None
        if bps is not None:
            result = {
                "id": candidate,
                "initial_cash_atoms": initial,
                "final_equity_atoms": initial + bps * initial // 10000,
                "return_bps": bps,
                "fills": 2,
                "fees_atoms": 1,
                "max_sampled_drawdown_bps": 20,
                "buys_halted": False,
            }
        folds.append(
            {
                "fold": i + 1,
                "train_start_ms": start - experiment.train * experiment.step,
                "train_end_ms": start - 1,
                "test_start_ms": start,
                "test_end_ms": start + experiment.test * experiment.step - 1,
                "training_candidates": [{"id": candidate, "eligible": bps is not None}],
                "selected_strategy": candidate if bps is not None else None,
                "test_result": result,
            }
        )
    total = sum(evaluated)
    mean = None if not evaluated else (abs(total) // len(evaluated)) * (-1 if total < 0 else 1)
    return {
        "mode": "offline_paper_archive_research",
        "source": research.history.SOURCE,
        "source_id": experiment.source_id,
        "live_orders_enabled": False,
        "input_bar_count": experiment.development_bars,
        "research": {
            "base_asset": experiment.base_asset,
            "quote_asset": "USDT",
            "quote_scale": research.study.TEMPLATE["quote_scale"],
            "config": {
                "train_bars": experiment.train,
                "test_bars": experiment.test,
                "min_train_fills": 1,
                "max_train_drawdown_bps": experiment.policy["max_drawdown_bps"],
            },
            "warmup_bars": experiment.warmup,
            "unused_trailing_bars": 0,
            "evaluated_folds": len(evaluated),
            "skipped_folds": len(returns) - len(evaluated),
            "positive_test_folds": sum(x > 0 for x in evaluated),
            "mean_test_return_bps": mean,
            "worst_test_drawdown_bps": 20 if evaluated else None,
            "folds": folds,
        },
    }


def synthetic_bars(experiment):
    start = research.history.midnight(experiment.start)
    return {
        "scenario": {
            "bars": [
                {
                    "open_ms": start + i * experiment.step,
                    "open": "100",
                    "high": "100",
                    "low": "100",
                    "close": "100",
                    "volume": "1",
                }
                for i in range(experiment.development_bars)
            ]
        }
    }


class ConsensusTests(unittest.TestCase):
    def assess(self, returns):
        return research.assess(report(returns), research.CANDIDATES[0]["id"])

    def test_fixed_grid_and_two_costs(self):
        cfg = research.template()
        self.assertEqual(len(cfg["strategies"]), 6)
        original = {"scenario": cfg}
        snapshot = copy.deepcopy(original)
        changed = research.variant(original, research.CANDIDATES[0], "stress")
        self.assertEqual(changed["scenario"]["execution"]["fee_bps"], 20)
        self.assertEqual(changed["scenario"]["execution"]["slippage_bps"], 10)
        self.assertEqual(len(changed["scenario"]["strategies"]), 1)
        self.assertEqual(original, snapshot)

    def test_positive_and_skipped_folds(self):
        good = self.assess([2] * 24)
        self.assertTrue(good["eligible"])
        self.assertEqual(good["independent_fold_sum_bps"], 48)
        sparse = self.assess([10] * 12 + [None] * 12)
        self.assertFalse(sparse["eligible"])
        self.assertEqual(sparse["evaluated_folds"], 12)
        self.assertIn("insufficient_active_folds", sparse["reasons"])
        self.assertFalse(sparse["compounded_return_computed"])

    def test_negative_chronological_block_and_no_candidate(self):
        result = self.assess([20] * 18 + [-1] * 6)
        self.assertFalse(result["eligible"])
        self.assertIn("negative_chronological_block", result["reasons"])
        self.assertFalse(self.assess([None] * 24)["eligible"])

    def test_fractional_positive_equity_is_not_positive_bps(self):
        data = report([0] * 24)
        data["research"]["folds"][0]["test_result"]["final_equity_atoms"] += 1
        data["research"]["positive_test_folds"] = 1
        result = research.assess(data, research.CANDIDATES[0]["id"])
        self.assertEqual(result["positive_folds_exact_equity"], 1)
        self.assertEqual(result["positive_folds_bps"], 0)
        self.assertFalse(result["eligible"])

    def test_reject_changed_fold_date_or_profit(self):
        for field in ("test_start_ms", "return_bps"):
            data = report([2] * 24)
            fold = data["research"]["folds"][0]
            if field == "test_start_ms":
                fold[field] += 1
            else:
                fold["test_result"][field] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                research.assess(data, research.CANDIDATES[0]["id"])

    def test_stress_failure_cannot_be_overridden_by_baseline_profit(self):
        good = self.assess([5] * 24)
        bad = self.assess([-1] * 24)
        rows = [
            {"id": c["id"], "profiles": {"baseline": good, "stress": bad}}
            for c in research.CANDIDATES
        ]
        self.assertIsNone(research.select(rows))
        rows[0]["profiles"]["stress"] = good
        self.assertEqual(research.select(rows), rows[0]["id"])
        rows[1]["profiles"]["stress"] = good
        self.assertEqual(research.select(rows), min(rows[0]["id"], rows[1]["id"]))

    def test_paired_diagnostics_do_not_treat_skips_as_evaluated_returns(self):
        baseline = self.assess([2, None, 4, None] + [1] * 20)
        stress = self.assess([-1, 3, None, None] + [1] * 20)
        context = [
            {"fold": i + 1, "regime": ("rising", "falling", "range")[i % 3]} for i in range(24)
        ]
        result = research.paired_diagnostics({"baseline": baseline, "stress": stress}, context)
        self.assertEqual(result["both_evaluated"], 21)
        self.assertEqual(result["baseline_only_evaluated"], 1)
        self.assertEqual(result["stress_only_evaluated"], 1)
        self.assertEqual(result["neither_evaluated"], 1)
        self.assertEqual(result["stress_minus_baseline_paired_sum_bps"], -3)
        self.assertEqual(result["positive_baseline_to_nonpositive_stress_folds"], 1)
        self.assertEqual(result["paired_baseline_fees_atoms"], 21)
        self.assertEqual(result["paired_stress_fees_atoms"], 21)
        self.assertEqual(sum(g["folds"] for g in result["regimes"].values()), 24)
        self.assertFalse(result["causal_cost_attribution_proven"])

    def test_paired_diagnostics_detect_changed_fills_and_refuse_misaligned_data(self):
        baseline = self.assess([2] * 24)
        stress = self.assess([1] * 24)
        stress["fold_fills"][0] = 3
        profiles = {"baseline": baseline, "stress": stress}
        context = [{"fold": i + 1, "regime": "range"} for i in range(24)]
        result = research.paired_diagnostics(profiles, context)
        self.assertEqual(result["different_fill_count_paired_folds"], 1)
        self.assertEqual(result["regimes"]["range"]["baseline_score_sum_bps"], 48)
        self.assertEqual(result["regimes"]["range"]["stress_score_sum_bps"], 24)
        context[0]["fold"] = 2
        with self.assertRaises(ValueError):
            research.paired_diagnostics(profiles, context)
        context[0]["fold"] = 1
        stress["fold_fees_atoms"].pop()
        with self.assertRaises(ValueError):
            research.paired_diagnostics(profiles, context)

    def test_four_hour_profile_preserves_strict_screen_on_new_dates(self):
        exp = research.FOUR_HOUR
        self.assertEqual(exp.development_bars, 672)
        self.assertEqual(exp.holdout_bars, 84)
        self.assertEqual(exp.policy["min_active_folds"], 14)
        self.assertEqual(exp.policy["min_positive_folds"], 11)
        self.assertEqual(research.template(exp)["timeframe"], "4h")
        data = report([2] * exp.folds, exp)
        candidate = research.CANDIDATES[0]["id"]
        result = research.assess(data, candidate, experiment=exp)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["chronological_block_sums_bps"], [14, 14, 14])
        with self.assertRaises(ValueError):
            research.assess(data, candidate)
        context = [{"fold": i + 1, "regime": "range"} for i in range(exp.folds)]
        paired = research.paired_diagnostics(
            {"baseline": result, "stress": result}, context, experiment=exp
        )
        self.assertEqual(paired["both_evaluated"], 21)

    def test_matched_market_profiles_have_same_dates_and_strict_policy(self):
        btc, eth = research.MATCHED_BTC, research.MATCHED_ETH
        self.assertEqual(btc.start, eth.start)
        self.assertEqual(btc.development_bars, eth.development_bars)
        self.assertEqual(btc.policy, eth.policy)
        self.assertNotEqual(btc.source_id, eth.source_id)
        for exp in (btc, eth):
            cfg = research.template(exp)
            self.assertEqual(cfg["market"]["base_asset"], exp.base_asset)
            self.assertEqual(cfg["execution"]["buy_lots"], exp.buy_lots)
            self.assertEqual(cfg["strategies"], research.CANDIDATES)
            candidate = research.CANDIDATES[0]["id"]
            result = research.assess(report([2] * exp.folds, exp), candidate, experiment=exp)
            self.assertTrue(result["eligible"])
        self.assertEqual(research.template()["market"]["base_asset"], "BTC")

    def test_rejects_cross_market_or_wrong_quote_report(self):
        btc, eth = research.MATCHED_BTC, research.MATCHED_ETH
        candidate = research.CANDIDATES[0]["id"]
        data = report([2] * btc.folds, btc)
        with self.assertRaisesRegex(ValueError, "unexpected_development_report"):
            research.assess(data, candidate, experiment=eth)
        data["source_id"] = eth.source_id
        with self.assertRaisesRegex(ValueError, "wrong_research_market"):
            research.assess(data, candidate, experiment=eth)
        data["research"]["base_asset"] = "ETH"
        data["research"]["quote_scale"] = 2
        with self.assertRaisesRegex(ValueError, "wrong_research_market"):
            research.assess(data, candidate, experiment=eth)

    def test_confirmation_profile_freezes_two_hypotheses_and_preserves_existing_grid(self):
        exp = research.CONFIRMED_CHANNEL
        grid = research.candidate_grid(exp)
        self.assertEqual([item["id"] for item in grid], ["channel-control", "channel-confirmed"])
        self.assertEqual(research.template(exp)["strategies"], grid)
        self.assertEqual(exp.policy, research.HOURLY.policy)
        self.assertEqual(exp.development_bars, 1344)
        self.assertEqual(exp.holdout_bars, 168)
        self.assertGreaterEqual(
            exp.start,
            research.MATCHED_BTC.start
            + research.timedelta(days=research.MATCHED_BTC.development_days + 7),
        )
        grid[0]["strategy"]["entry_period"] = 3
        self.assertEqual(research.candidate_grid(exp)[0]["strategy"]["entry_period"], 20)
        self.assertEqual(len(research.candidate_grid()), 6)

    def test_confirmation_comparison_distinguishes_common_and_skipped_folds(self):
        left = self.assess([2, None, -1, None] + [0] * 20)
        right = self.assess([3, 4, None, None] + [0] * 20)
        result = research.compare_confirmation(
            [
                {"id": "channel-control", "profiles": {"baseline": left, "stress": left}},
                {"id": "channel-confirmed", "profiles": {"baseline": right, "stress": right}},
            ]
        )
        row = result["profiles"]["stress"]
        self.assertEqual(row["both_evaluated"], 21)
        self.assertEqual(row["control_only_evaluated"], 1)
        self.assertEqual(row["confirmed_only_evaluated"], 1)
        self.assertEqual(row["neither_evaluated"], 1)
        self.assertEqual(row["paired_improved_folds"], 1)
        self.assertEqual(row["paired_tied_folds"], 20)
        self.assertEqual(row["paired_score_delta_bps"], 1)
        self.assertEqual(row["all_fold_score_delta_bps_skipped_as_zero"], 6)
        self.assertFalse(result["selection_uses_comparison"])
        self.assertFalse(result["causal_filter_effect_proven"])

    def test_confirmation_screen_does_not_admit_failed_cost_profile(self):
        exp = research.CONFIRMED_CHANNEL
        good = self.assess([3] * 24)
        bad = self.assess([-2] * 24)
        rows = [
            {"id": item["id"], "profiles": {"baseline": good, "stress": bad}}
            for item in research.candidate_grid(exp)
        ]
        self.assertIsNone(research.select(rows, experiment=exp))
        rows[1]["profiles"]["stress"] = good
        self.assertEqual(research.select(rows, experiment=exp), "channel-confirmed")
        with self.assertRaises(ValueError):
            research.select(rows)

    def test_pretest_label_cannot_depend_on_test_or_future_prices(self):
        for exp in (research.HOURLY, research.FOUR_HOUR):
            with self.subTest(experiment=exp.name):
                data = synthetic_bars(exp)
                before = research.pretest_context(data, experiment=exp)
                test_end = exp.warmup + exp.train + exp.test - 1
                data["scenario"]["bars"][test_end].update(high="110", close="110")
                after = research.pretest_context(data, experiment=exp)
                realized = research.development_context(data, experiment=exp)
                self.assertEqual(before[0], after[0])
                self.assertEqual(after[0]["regime"], "range")
                self.assertEqual(realized[0]["regime"], "rising")
                self.assertEqual(after[1]["regime"], "rising")
                self.assertEqual(after[0]["end_close_ms"], after[0]["test_start_ms"] - 1)

    def test_transition_counts_are_exact_and_require_strict_boundary(self):
        exp = research.FOUR_HOUR
        data = synthetic_bars(exp)
        test_end = exp.warmup + exp.train + exp.test - 1
        data["scenario"]["bars"][test_end].update(low="90", close="90")
        prior = research.pretest_context(data, experiment=exp)
        realized = research.development_context(data, experiment=exp)
        result = research.regime_transitions(prior, realized, experiment=exp)
        self.assertEqual(result["folds"], 21)
        self.assertEqual(result["same_regime_folds"], 19)
        self.assertEqual(result["counts"]["range"]["falling"], 1)
        self.assertEqual(result["counts"]["falling"]["range"], 1)
        self.assertFalse(result["predictive_validity_proven"])
        self.assertFalse(result["selection_uses_context"])
        prior[0]["end_close_ms"] += 1
        with self.assertRaises(ValueError):
            research.regime_transitions(prior, realized, experiment=exp)

    def test_pretest_refuses_shifted_history(self):
        exp = research.FOUR_HOUR
        data = synthetic_bars(exp)
        index = exp.warmup + exp.train - 1
        data["scenario"]["bars"][index]["open_ms"] += exp.step
        with self.assertRaises(ValueError):
            research.pretest_context(data, experiment=exp)

    def test_holdout_requires_profit_fills_and_risk(self):
        good = {"return_bps": 1, "fills": 2, "drawdown_bps": 20, "buys_halted": False}
        self.assertTrue(research.holdout_pass(good))
        for key, value in (
            ("return_bps", 0),
            ("fills", 1),
            ("drawdown_bps", 1001),
            ("buys_halted", True),
        ):
            self.assertFalse(research.holdout_pass({**good, key: value}))


if __name__ == "__main__":
    unittest.main()
