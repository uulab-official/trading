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
    cfg["bars"] = [{"open_ms": start + i * C.STEP} for i in range(C.DEV_BARS)]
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
        **{k: original[k] for k in ("source", "source_id", "archive_head_sha256", "range_end_sha256")},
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
            attempts=[{"filled_lots": 1, "fee_atoms": 1}],
        )
        row["equity_curve"][-1]["equity_atoms"] = initial + 50
        result = continuous.summarize(report, envelope)[0]
        self.assertEqual(result["position_value_atoms_at_last_mark"], 150)
        self.assertFalse(result["terminal_liquidation_performed"])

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
                row["attempts"] = [{"filled_lots": 1, "fee_atoms": 1}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                continuous.summarize(report, envelope)


if __name__ == "__main__":
    unittest.main()
