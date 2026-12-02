"""Synthetic, network-free FIFO evidence and accounting regression tests."""

import copy
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_fifo_review as fifo
from tools import binance_live_spot_draft as live
from tools import binance_live_spot_evidence as evidence
from tools import binance_testnet_readonly as broker

NOW = 1_800_000_000_000
ACCOUNT = "a" * 64
FLAGS = {"canTrade": True, "canWithdraw": False, "canDeposit": True}


def account(holdings, updated):
    return {
        "account_ref": ACCOUNT,
        "account_update_ms": updated,
        "account_flags": dict(FLAGS),
        "balances": [
            {"asset": asset, "free": amount, "locked": "0"}
            for asset, amount in sorted(holdings.items())
            if amount != "0"
        ],
    }


def fixture(index, side, qty, price, fee, fee_asset, before, after):
    created = NOW + index * 10_000
    terms = live.order.order_terms("BTC", side, qty, price, "1000", f"fixture-{index}")
    plan = {
        "version": 1,
        "mode": "draft_live_spot_ioc_plan",
        "account_ref": ACCOUNT,
        "terms": terms,
        "created_ms": created - 3000,
        "expires_ms": created - 3000 + live.MAX_PLAN_AGE_MS,
        "test_validation_passed": True,
        "matching_order_sent": False,
        "gross_cap_excludes_fees": True,
        "automatic_execution_approved": False,
    }
    quote = evidence.decimal_text(Fraction(qty) * Fraction(price))
    observed = {
        "symbol": "BTCUSDT",
        "client_id": terms["client_id"],
        "order_id": index,
        "created_ms": created,
        "updated_ms": created,
        "status": "FILLED",
        "filled_qty": qty,
        "cumulative_quote_qty": quote,
        "full_ledger_reconciled": False,
        "safe_to_retry": False,
    }
    trades = [
        {
            "trade_id": index,
            "order_id": index,
            "price": price,
            "qty": qty,
            "quote_qty": quote,
            "fee": fee,
            "fee_asset": fee_asset,
            "time_ms": created,
            "buyer": side == "BUY",
            "maker": False,
        }
    ]
    baseline = {
        "version": 1,
        "mode": balance.MODE,
        "plan_sha256": "1" * 64,
        "started_ms": created - 3000,
        "finished_ms": created - 2500,
        "account": account(before, created - 3000),
        "all_symbol_open_orders_empty": True,
        "matching_order_sent": False,
        "live_automation_approved": False,
    }
    totals = evidence.totals(terms, observed, trades)
    post = account(after, created)
    report = {
        "version": 2,
        "mode": "draft_live_spot_terminal_trade_evidence",
        "account_ref": ACCOUNT,
        "plan_sha256": "1" * 64,
        "ack_sha256": None,
        "ack_correlated": False,
        "started_ms": created + 500,
        "finished_ms": created + 1000,
        "order": observed,
        "trades": trades,
        "trade_count": len(trades),
        "totals": totals,
        "order_trade_totals_match": True,
        "account_reads_equal": True,
        "baseline_sha256": "2" * 64,
        "post_account": post,
        "all_symbol_open_orders_empty": True,
        "balance_comparison": balance.compare(
            baseline, post, observed, totals["net_asset_deltas"], observed_ms=created + 1000
        ),
        "balance_deltas_independently_reconciled": False,
        "full_ledger_reconciled": False,
        "journal_updated": False,
        "safe_to_retry": False,
        "safe_to_submit": False,
        "live_automation_approved": False,
    }
    return plan, baseline, report


def audited(item):
    plan, baseline, report = item
    return fifo.audit_order(report, plan, baseline, plan_sha="1" * 64, baseline_sha="2" * 64)


class FIFOReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fixtures = [
            fixture(
                1,
                "BUY",
                "2",
                "10",
                "0.1",
                "BTC",
                {"USDT": "100"},
                {"USDT": "80", "BTC": "1.9"},
            ),
            fixture(
                2,
                "BUY",
                "1",
                "20",
                "0.2",
                "USDT",
                {"USDT": "80", "BTC": "1.9"},
                {"USDT": "59.8", "BTC": "2.9"},
            ),
            fixture(
                3,
                "SELL",
                "2",
                "30",
                "0.3",
                "USDT",
                {"USDT": "59.8", "BTC": "2.9"},
                {"USDT": "119.5", "BTC": "0.9"},
            ),
        ]

    def test_fifo_partial_inventory_and_two_fee_currencies(self):
        result = fifo.replay([audited(item) for item in self.fixtures], ACCOUNT)
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(Fraction("37.68")))
        self.assertEqual(result["remaining_cost_usdt"], fifo.exact(Fraction("18.18")))
        self.assertEqual(result["ending_cash_usdt"], fifo.exact(Fraction("119.5")))
        self.assertEqual(result["positions"][0]["quantity"], fifo.exact(Fraction("0.9")))
        self.assertTrue(result["cash_cost_pnl_identity_matches"])
        self.assertFalse(result["actual_realized_profit_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_fifo_nonterminating_cost_basis_stays_exact(self):
        sell = fixture(
            2,
            "SELL",
            "0.5",
            "20",
            "0",
            "USDT",
            {"USDT": "80", "BTC": "1.9"},
            {"USDT": "90", "BTC": "1.4"},
        )
        result = fifo.replay([audited(self.fixtures[0]), audited(sell)], ACCOUNT)
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(Fraction(90, 19)))
        self.assertEqual(result["remaining_cost_usdt"], fifo.exact(Fraction(280, 19)))

    def test_sell_base_fee_consumes_inventory_cost(self):
        sell = fixture(
            2,
            "SELL",
            "1",
            "20",
            "0.1",
            "BTC",
            {"USDT": "80", "BTC": "1.9"},
            {"USDT": "100", "BTC": "0.8"},
        )
        result = fifo.replay([audited(self.fixtures[0]), audited(sell)], ACCOUNT)
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(Fraction(160, 19)))

    def test_refuses_changed_totals_post_balances_and_unsafe_flags(self):
        item = copy.deepcopy(self.fixtures[0])
        item[2]["totals"]["gross_quote"] = "21"
        with self.assertRaisesRegex(broker.Refused, "trade_totals_mismatch"):
            audited(item)
        item = copy.deepcopy(self.fixtures[0])
        item[2]["post_account"]["balances"][1]["free"] = "81"
        with self.assertRaisesRegex(broker.Refused, "balance_comparison_mismatch"):
            audited(item)
        item = copy.deepcopy(self.fixtures[0])
        item[2]["safe_to_submit"] = True
        with self.assertRaisesRegex(broker.Refused, "unsafe_report_flag"):
            audited(item)

    def test_refuses_duplicate_trade_and_unexplained_balance_change(self):
        rows = [audited(item) for item in self.fixtures]
        changed = copy.deepcopy(rows)
        changed[1]["trades"][0]["trade_id"] = changed[0]["trades"][0]["trade_id"]
        with self.assertRaisesRegex(broker.Refused, "duplicate_trade"):
            fifo.replay(changed, ACCOUNT)
        changed = copy.deepcopy(rows)
        changed[1]["before"]["USDT"] += 1
        with self.assertRaisesRegex(broker.Refused, "balance_chain_discontinuity"):
            fifo.replay(changed, ACCOUNT)

    def test_refuses_preexisting_cost_basis_and_third_asset_fee(self):
        rows = [audited(item) for item in self.fixtures]
        with self.assertRaisesRegex(broker.Refused, "cash_only_origin_required"):
            fifo.replay(rows[1:], ACCOUNT)
        changed = copy.deepcopy(rows)
        changed[0]["trades"][0]["fee_asset"] = "BNB"
        with self.assertRaisesRegex(broker.Refused, "third_asset_fee_unsupported"):
            fifo.replay(changed, ACCOUNT)

    def test_manifest_cli_replays_pinned_files_without_overwrite(self):
        entries = []
        for index, (plan, baseline, report) in enumerate(self.fixtures):
            paths = {}
            plan_sha = broker.publish(self.root / f"plan-{index}.json", plan)
            baseline["plan_sha256"] = plan_sha
            baseline_sha = broker.publish(self.root / f"baseline-{index}.json", baseline)
            report.update(plan_sha256=plan_sha, baseline_sha256=baseline_sha)
            report_sha = broker.publish(self.root / f"report-{index}.json", report)
            for key, stem, sha in (
                ("plan", "plan", plan_sha),
                ("baseline", "baseline", baseline_sha),
                ("evidence", "report", report_sha),
            ):
                paths[key] = {"file": f"{stem}-{index}.json", "sha256": sha}
            entries.append({**paths, "ack": None})
        manifest = {
            "version": 1,
            "mode": "offline_spot_fifo_manifest",
            "account_ref": ACCOUNT,
            "orders": entries,
        }
        path = self.root / "manifest.json"
        sha = broker.publish(path, manifest)
        output = self.root / "review.json"
        args = [
            "--manifest",
            str(path),
            "--expected-manifest-sha256",
            sha,
            "--output",
            str(output),
        ]
        self.assertEqual(fifo.main(args), 0)
        original = output.read_bytes()
        self.assertEqual(fifo.main(args), 2)
        self.assertEqual(output.read_bytes(), original)
        result = fifo.read_manifest(path, sha)
        self.assertEqual(result["fifo_realized_pnl_usdt"]["display"], "37.68")
        manifest["orders"][0]["plan"]["file"] = "../plan-0.json"
        bad = self.root / "bad.json"
        bad_sha = broker.publish(bad, manifest)
        with self.assertRaisesRegex(broker.Refused, "unsafe_or_duplicate_file"):
            fifo.read_manifest(bad, bad_sha)


if __name__ == "__main__":
    unittest.main()
