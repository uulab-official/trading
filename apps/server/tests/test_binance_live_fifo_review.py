"""Synthetic, network-free FIFO evidence and accounting regression tests."""

import copy
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_control_center as center
from tools import binance_live_fifo_review as fifo
from tools import binance_live_pnl_review as pnl
from tools import binance_live_spot_draft as live
from tools import binance_live_spot_evidence as evidence
from tools import binance_public_archive as archive
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk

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

    def opening_fixture(self):
        self.fixtures = [
            fixture(
                1,
                "BUY",
                "1",
                "20",
                "0.1",
                "BNB",
                {"USDT": "100", "BTC": "2", "BNB": "1"},
                {"USDT": "80", "BTC": "3", "BNB": "0.9"},
            ),
            fixture(
                2,
                "SELL",
                "1.5",
                "30",
                "0.2",
                "BNB",
                {"USDT": "80", "BTC": "3", "BNB": "0.9"},
                {"USDT": "125", "BTC": "1.5", "BNB": "0.7"},
            ),
        ]
        first_ms = self.fixtures[0][1]["started_ms"]
        return {
            "version": 1,
            "mode": "operator_supplied_opening_lots",
            "account_ref": ACCOUNT,
            "as_of_ms": first_ms,
            "lots": [
                {
                    "sequence": 1,
                    "asset": "BTC",
                    "acquired_ms": first_ms - 3000,
                    "quantity": "1",
                    "cost_usdt": "8",
                },
                {
                    "sequence": 2,
                    "asset": "BTC",
                    "acquired_ms": first_ms - 2000,
                    "quantity": "1",
                    "cost_usdt": "12",
                },
                {
                    "sequence": 3,
                    "asset": "BNB",
                    "acquired_ms": first_ms - 1000,
                    "quantity": "1",
                    "cost_usdt": "40",
                },
            ],
        }

    def test_opening_lots_and_third_asset_fees_preserve_cost_identity(self):
        opening = self.opening_fixture()
        result = fifo.replay([audited(item) for item in self.fixtures], ACCOUNT, opening=opening)
        self.assertEqual(result["initial_cash_usdt"], fifo.exact(100))
        self.assertEqual(result["opening_inventory_cost_usdt"], fifo.exact(60))
        self.assertEqual(result["initial_cost_basis_usdt"], fifo.exact(160))
        self.assertEqual(result["ending_cash_usdt"], fifo.exact(125))
        self.assertEqual(result["remaining_cost_usdt"], fifo.exact(54))
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(19))
        self.assertEqual(result["third_asset_fee_cost_usdt"], {"BNB": fifo.exact(12)})
        self.assertEqual(result["fees_by_asset"]["BNB"], fifo.exact(Fraction("0.3")))
        self.assertEqual(result["orders"][0]["fifo_realized_pnl_usdt"], fifo.exact(-4))
        self.assertFalse(result["opening_cost_basis_authenticated"])
        self.assertFalse(result["actual_realized_profit_verified"])

    def test_opening_lots_reject_wrong_account_quantity_time_and_order(self):
        opening = self.opening_fixture()
        rows = [audited(item) for item in self.fixtures]
        for field, value, message in (
            ("account_ref", "b" * 64, "opening_account_mismatch"),
            ("as_of_ms", opening["as_of_ms"] + 1, "opening_time_mismatch"),
        ):
            changed = copy.deepcopy(opening)
            changed[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(broker.Refused, message):
                fifo.replay(rows, ACCOUNT, opening=changed)
        for field, value, message in (
            ("quantity", "2", "opening_inventory_balance_mismatch"),
            ("cost_usdt", "0", "nonpositive_decimal"),
            ("sequence", 3, "opening_lot_sequence"),
            ("acquired_ms", opening["as_of_ms"] - 4000, "opening_lot_time_regressed"),
        ):
            changed = copy.deepcopy(opening)
            changed["lots"][1][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(broker.Refused, message):
                fifo.replay(rows, ACCOUNT, opening=changed)

    def test_opening_lots_allow_zero_cash_but_refuse_untracked_fee_inventory(self):
        opening = self.opening_fixture()
        sell = fixture(
            2,
            "SELL",
            "1",
            "30",
            "0",
            "USDT",
            {"BTC": "1"},
            {"USDT": "30"},
        )
        opening = {
            **opening,
            "as_of_ms": sell[1]["started_ms"],
            "lots": [
                {
                    "sequence": 1,
                    "asset": "BTC",
                    "acquired_ms": NOW,
                    "quantity": "1",
                    "cost_usdt": "10",
                }
            ],
        }
        result = fifo.replay([audited(sell)], ACCOUNT, opening=opening)
        self.assertEqual(result["initial_cash_usdt"], fifo.exact(0))
        self.assertEqual(result["initial_cost_basis_usdt"], fifo.exact(10))
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(20))
        row = audited(sell)
        row["trades"][0].update(fee="0.1", fee_asset="BNB")
        with self.assertRaisesRegex(broker.Refused, "third_asset_fee_cost_basis_missing"):
            fifo.replay([row], ACCOUNT, opening=opening)

    def test_manifest_v2_requires_pinned_unique_opening_file(self):
        opening = self.opening_fixture()
        manifest, path, sha = self.save_manifest(opening=opening)
        result = fifo.read_manifest(path, sha)
        self.assertEqual(result["opening_sha256"], manifest["opening"]["sha256"])
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(19))
        manifest["opening"]["sha256"] = "0" * 64
        bad_path = self.root / "bad-opening-manifest.json"
        bad_sha = broker.publish(bad_path, manifest)
        with self.assertRaises(broker.Refused):
            fifo.read_manifest(bad_path, bad_sha)

    def test_opening_cost_based_pnl_and_dashboard_are_not_period_returns(self):
        opening = self.opening_fixture()
        self.valuation_fixture(opening=opening, marks_by_asset={"BNB": "50", "BTC": "20"})
        result = pnl.value_portfolio(**self.valuation_inputs)
        self.assertEqual(result["estimated_equity_usdt"], fifo.exact(190))
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(19))
        self.assertEqual(result["unrealized_pnl_usdt"], fifo.exact(11))
        self.assertEqual(result["total_pnl_usdt"], fifo.exact(30))
        self.assertEqual(result["indicative_total_return_pct"], fifo.exact(Fraction("18.75")))
        self.assertEqual(result["return_basis"], "opening_cost_basis")
        self.assertFalse(result["period_return_verified"])
        self.assertFalse(result["actual_profit_verified"])
        with patch.object(broker, "now_ms", return_value=self.valuation_inputs["now"]):
            page = self.root / "opening-pnl.html"
            args = self.valuation_args + ["--output", str(page), "--format", "html"]
            self.assertEqual(pnl.main(args), 0)
        content = page.read_text()
        self.assertIn("추정 원가 기준 수익률", content)
        self.assertIn("제3 자산 수수료 장부 비용", content)
        self.assertIn("기간 수익률이 아닙니다", content)

    def funding_fixture(self, *, withdrawal="10", deposit="50"):
        funded = evidence.decimal_text(Fraction(80) + Fraction(deposit))
        second = evidence.decimal_text(Fraction(60) + Fraction(deposit))
        third = evidence.decimal_text(Fraction(60) + Fraction(deposit) - Fraction(withdrawal))
        final = evidence.decimal_text(Fraction(120) + Fraction(deposit) - Fraction(withdrawal))
        self.fixtures = [
            fixture(
                1,
                "BUY",
                "2",
                "10",
                "0",
                "USDT",
                {"USDT": "100"},
                {"USDT": "80", "BTC": "2"},
            ),
            fixture(
                2,
                "BUY",
                "1",
                "20",
                "0",
                "USDT",
                {"USDT": funded, "BTC": "2"},
                {"USDT": second, "BTC": "3"},
            ),
            fixture(
                3,
                "SELL",
                "2",
                "30",
                "0",
                "USDT",
                {"USDT": third, "BTC": "3"},
                {"USDT": final, "BTC": "1"},
            ),
        ]
        return {
            "version": 1,
            "mode": "operator_asserted_usdt_cash_flows",
            "account_ref": ACCOUNT,
            "events": [
                {
                    "sequence": 1,
                    "event_id": "deposit-1",
                    "time_ms": NOW + 13_000,
                    "kind": "deposit",
                    "amount_usdt": deposit,
                },
                {
                    "sequence": 2,
                    "event_id": "withdraw-1",
                    "time_ms": NOW + 23_000,
                    "kind": "withdrawal",
                    "amount_usdt": withdrawal,
                },
            ],
        }

    def test_funding_movements_match_gaps_without_counting_as_profit(self):
        funding = self.funding_fixture()
        rows = [audited(item) for item in self.fixtures]
        with self.assertRaisesRegex(broker.Refused, "balance_chain_discontinuity"):
            fifo.replay(rows, ACCOUNT)
        result = fifo.replay(rows, ACCOUNT, funding=funding)
        self.assertEqual(result["ending_cash_usdt"], fifo.exact(160))
        self.assertEqual(result["remaining_cost_usdt"], fifo.exact(20))
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(40))
        self.assertEqual(result["net_funding_usdt"], fifo.exact(40))
        self.assertEqual(result["deposited_usdt"], fifo.exact(50))
        self.assertEqual(result["withdrawn_usdt"], fifo.exact(10))
        self.assertEqual(result["funding_event_count"], 2)
        self.assertTrue(result["asserted_cash_flows_match_observed_gaps"])
        self.assertFalse(result["funding_flows_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_funding_rejects_duplicate_wrong_amount_time_and_cash_deficit(self):
        funding = self.funding_fixture()
        rows = [audited(item) for item in self.fixtures]
        changed = copy.deepcopy(funding)
        changed["events"][1]["event_id"] = changed["events"][0]["event_id"]
        with self.assertRaisesRegex(broker.Refused, "duplicate_funding_event"):
            fifo.replay(rows, ACCOUNT, funding=changed)
        for index, field, value, message in (
            (0, "amount_usdt", "51", "balance_chain_discontinuity"),
            (0, "time_ms", NOW + 11_000, "funding_outside_observation_gap"),
            (0, "time_ms", NOW + 17_000, "funding_outside_observation_gap"),
            (1, "time_ms", NOW + 32_000, "balance_chain_discontinuity"),
            (1, "amount_usdt", "1000", "funding_withdrawal_exceeds_cash"),
        ):
            changed = copy.deepcopy(funding)
            changed["events"][index][field] = value
            with (
                self.subTest(field=field, value=value),
                self.assertRaisesRegex(broker.Refused, message),
            ):
                fifo.replay(rows, ACCOUNT, funding=changed)

    def test_funding_refuses_other_assets_and_unconsumed_events(self):
        funding = self.funding_fixture()
        rows = [audited(item) for item in self.fixtures]
        rows[1]["before"]["BTC"] += 1
        with self.assertRaisesRegex(broker.Refused, "balance_chain_discontinuity"):
            fifo.replay(rows, ACCOUNT, funding=funding)
        rows = [audited(item) for item in self.fixtures]
        funding["events"].append(
            {
                "sequence": 3,
                "event_id": "late-event",
                "time_ms": NOW + 33_000,
                "kind": "deposit",
                "amount_usdt": "1",
            }
        )
        with self.assertRaisesRegex(broker.Refused, "funding_outside_observation_gap"):
            fifo.replay(rows, ACCOUNT, funding=funding)

    def test_funding_with_opening_inventory_and_third_asset_fees(self):
        opening = self.opening_fixture()
        self.fixtures[1] = fixture(
            2,
            "SELL",
            "1.5",
            "30",
            "0.2",
            "BNB",
            {"USDT": "100", "BTC": "3", "BNB": "0.9"},
            {"USDT": "145", "BTC": "1.5", "BNB": "0.7"},
        )
        funding = {
            "version": 1,
            "mode": "operator_asserted_usdt_cash_flows",
            "account_ref": ACCOUNT,
            "events": [
                {
                    "sequence": 1,
                    "event_id": "funding-1",
                    "time_ms": NOW + 13_000,
                    "kind": "deposit",
                    "amount_usdt": "20",
                }
            ],
        }
        manifest, path, sha = self.save_manifest(opening=opening, funding=funding)
        result = fifo.read_manifest(path, sha)
        self.assertEqual(result["opening_sha256"], manifest["opening"]["sha256"])
        self.assertEqual(result["funding_sha256"], manifest["funding"]["sha256"])
        self.assertEqual(result["ending_cash_usdt"], fifo.exact(145))
        self.assertEqual(result["initial_cost_basis_usdt"], fifo.exact(160))
        self.assertEqual(result["remaining_cost_usdt"], fifo.exact(54))
        self.assertEqual(result["net_funding_usdt"], fifo.exact(20))
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(19))

    def test_manifest_v3_requires_pinned_funding_file(self):
        funding = self.funding_fixture()
        manifest, path, sha = self.save_manifest(funding=funding)
        result = fifo.read_manifest(path, sha)
        self.assertEqual(result["funding_sha256"], manifest["funding"]["sha256"])
        self.assertEqual(result["net_funding_usdt"], fifo.exact(40))
        manifest["funding"]["sha256"] = "0" * 64
        bad = self.root / "bad-funding.json"
        bad_sha = broker.publish(bad, manifest)
        with self.assertRaises(broker.Refused):
            fifo.read_manifest(bad, bad_sha)

    def test_marked_pnl_with_funding_excludes_deposits_and_suppresses_returns(self):
        funding = self.funding_fixture()
        self.valuation_fixture(funding=funding)
        result = pnl.value_portfolio(**self.valuation_inputs)
        self.assertEqual(result["estimated_equity_usdt"], fifo.exact(180))
        self.assertEqual(result["total_pnl_usdt"], fifo.exact(40))
        self.assertEqual(result["net_funding_usdt"], fifo.exact(40))
        self.assertIsNone(result["indicative_total_return_pct"])
        self.assertEqual(result["return_basis"], "unavailable_external_cash_flows")
        self.assertFalse(result["funding_flows_verified"])
        page = center.render(self.valuation_inputs["audited"], performance=result)
        self.assertIn("수익률 (산출 보류)", page)
        self.assertIn("산출 불가", page)
        self.assertIn("신고 순입출금", page)
        self.assertIn("손익에서 순입출금을 제외", page)

    def test_offsetting_funding_still_prevents_misleading_return_ratio(self):
        funding = self.funding_fixture(withdrawal="50")
        self.valuation_fixture(funding=funding)
        result = pnl.value_portfolio(**self.valuation_inputs)
        self.assertEqual(result["net_funding_usdt"], fifo.exact(0))
        self.assertEqual(result["total_pnl_usdt"], fifo.exact(40))
        self.assertIsNone(result["indicative_total_return_pct"])

    def save_manifest(self, *, opening=None, funding=None):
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
        if opening is not None:
            manifest["version"] = 2
            opening_sha = broker.publish(self.root / "opening.json", opening)
            manifest["opening"] = {"file": "opening.json", "sha256": opening_sha}
        if funding is not None:
            manifest["version"] = 3
            manifest.setdefault("opening", None)
            funding_sha = broker.publish(self.root / "funding.json", funding)
            manifest["funding"] = {"file": "funding.json", "sha256": funding_sha}
        path = self.root / "manifest.json"
        sha = broker.publish(path, manifest)
        return manifest, path, sha

    def test_manifest_cli_replays_pinned_files_without_overwrite(self):
        manifest, path, sha = self.save_manifest()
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

    def valuation_fixture(self, *, opening=None, funding=None, marks_by_asset=None):
        _, manifest, manifest_sha = self.save_manifest(opening=opening, funding=funding)
        ledger = fifo.read_manifest(manifest, manifest_sha)
        readonly_ref = "b" * 64
        step = 60_000
        start = NOW - 2 * step
        now = NOW + step + archive.CLOSE_GRACE_MS
        path = self.root / "archive.sqlite"
        archive.create(path, "BTCUSDT", "1m", start, 2)
        prices = ("10", "10", "20")

        def fetch(route, params):
            if route == "time":
                return {"serverTime": now}
            rows = []
            for i in range(params["limit"]):
                stamp = params["startTime"] + i * step
                price = prices[(stamp - start) // step]
                rows.append(
                    [
                        stamp,
                        price,
                        price,
                        price,
                        price,
                        "1",
                        stamp + step - 1,
                        "0",
                        1,
                        "0",
                        "0",
                        "0",
                    ]
                )
            return rows

        self.assertEqual(archive.sync_once(path, fetch=fetch, clock=lambda: now), "caught_up")
        head = archive.status(path, clock=lambda: now)["head_sha256"]
        policy = {
            "version": 1,
            "base": "BTC",
            "interval": "1m",
            "strategy_id": "fixture-ma",
            "fast": 1,
            "slow": 2,
            "max_order_notional": "100",
            "max_total_exposure_bps": 3000,
            "max_asset_exposure_bps": 2000,
            "max_daily_loss_bps": 500,
            "max_drawdown_bps": 1000,
            "fee_buffer_bps": 20,
            "max_age_ms": 120_000,
            "max_price_deviation_bps": 100,
        }
        baseline = {
            "version": 1,
            "mode": "operator_supplied_equity_baseline",
            "account_ref": readonly_ref,
            "utc_day": risk.utc_day(now),
            "as_of_ms": now - 3000,
            "day_start_equity": "100",
            "peak_equity": "150",
        }
        state = {
            "version": 1,
            "mode": "operator_supplied_spot_risk_snapshot",
            "account_ref": readonly_ref,
            "as_of_ms": now,
            "utc_day": risk.utc_day(now),
            "day_start_equity": baseline["day_start_equity"],
            "peak_equity": baseline["peak_equity"],
            "balances": copy.deepcopy(self.fixtures[-1][2]["post_account"]["balances"]),
            "marks": [
                {"asset": asset, "price": price, "observed_ms": now - 500}
                for asset, price in sorted((marks_by_asset or {"BTC": "20"}).items())
            ],
            "unresolved_orders": 0,
            "operator_stop": False,
        }
        window = risk.capture_window(path, head, policy, clock=lambda: now)
        review = risk.review(
            window,
            policy,
            state,
            side="BUY",
            quantity="0.1",
            limit_price="20",
            now=now,
        )
        policy_path = self.root / "policy.json"
        baseline_path = self.root / "equity-baseline.json"
        policy_sha = broker.publish(policy_path, policy)
        baseline_sha = broker.publish(baseline_path, baseline)
        receipt = {
            "version": 1,
            "mode": "draft_live_readonly_risk_capture",
            "started_ms": now - 1000,
            "finished_ms": now,
            "state": state,
            "account_reads_equal": True,
            "readonly_key_permissions_checked": True,
            "all_symbol_open_orders_empty": True,
            "account_read_source": "signed_spot_account",
            "mark_source": "public_recent_trade_exchange_timestamp",
            "funding_flows_verified": False,
            "equity_baseline_verified": False,
            "atomic_broker_snapshot": False,
            "market_price_executable": False,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "policy_sha256": policy_sha,
            "baseline_sha256": baseline_sha,
            "review": review,
        }
        capture_path = self.root / "capture.json"
        capture_sha = broker.publish(capture_path, receipt)
        binding = {
            "version": 1,
            "mode": "operator_asserted_spot_account_binding",
            "fifo_account_ref": ACCOUNT,
            "readonly_account_ref": readonly_ref,
            "manifest_sha256": manifest_sha,
            "capture_sha256": capture_sha,
        }
        binding_path = self.root / "binding.json"
        binding_sha = broker.publish(binding_path, binding)
        audited = center.audit_capture(
            receipt,
            policy,
            baseline,
            center.retained_window(path, receipt, policy),
            policy_sha=policy_sha,
            baseline_sha=baseline_sha,
            now=now,
        )
        args = ["--archive", str(path)]
        for name, file, digest in (
            ("manifest", manifest, manifest_sha),
            ("capture", capture_path, capture_sha),
            ("policy", policy_path, policy_sha),
            ("baseline", baseline_path, baseline_sha),
            ("binding", binding_path, binding_sha),
        ):
            args.extend(["--" + name, str(file), "--" + name + "-sha256", digest])
        self.valuation_args = args
        self.valuation_inputs = {
            "ledger": ledger,
            "receipt": receipt,
            "policy": policy,
            "audited": audited,
            "binding": binding,
            "manifest_sha": manifest_sha,
            "capture_sha": capture_sha,
            "now": now,
        }

    def test_marked_pnl_reconciles_exact_cash_cost_and_inventory(self):
        self.valuation_fixture()
        result = pnl.value_portfolio(**self.valuation_inputs)
        self.assertEqual(result["fifo_realized_pnl_usdt"], fifo.exact(Fraction("37.68")))
        self.assertEqual(result["unrealized_pnl_usdt"], fifo.exact(Fraction("-0.18")))
        self.assertEqual(result["total_pnl_usdt"], fifo.exact(Fraction("37.5")))
        self.assertEqual(result["estimated_equity_usdt"], fifo.exact(Fraction("137.5")))
        self.assertEqual(result["indicative_total_return_pct"], fifo.exact(Fraction("37.5")))
        self.assertTrue(result["balance_quantities_match"])
        self.assertFalse(result["same_broker_account_authenticated"])
        self.assertFalse(result["actual_profit_verified"])
        self.assertFalse(result["safe_to_submit"])

    def test_pnl_rejects_changed_balances_and_locked_holdings(self):
        self.valuation_fixture()
        changed = copy.deepcopy(self.valuation_inputs)
        changed["receipt"]["state"]["balances"][0]["free"] = "0.8"
        with self.assertRaisesRegex(broker.Refused, "valuation_balance_mismatch"):
            pnl.value_portfolio(**changed)
        changed = copy.deepcopy(self.valuation_inputs)
        changed["receipt"]["state"]["balances"][0].update(free="0.8", locked="0.1")
        with self.assertRaisesRegex(broker.Refused, "locked_assets_unsupported"):
            pnl.value_portfolio(**changed)

    def test_pnl_requires_pinned_cross_key_binding_and_temporal_order(self):
        self.valuation_fixture()
        changed = copy.deepcopy(self.valuation_inputs)
        changed["binding"]["readonly_account_ref"] = "c" * 64
        with self.assertRaisesRegex(broker.Refused, "account_binding_mismatch"):
            pnl.value_portfolio(**changed)
        changed = copy.deepcopy(self.valuation_inputs)
        changed["receipt"]["started_ms"] = changed["ledger"]["last_evidence_finished_ms"] - 1
        with self.assertRaises(broker.Refused):
            pnl.value_portfolio(**changed)
        changed = copy.deepcopy(self.valuation_inputs)
        changed["receipt"]["state"]["marks"][0]["observed_ms"] = (
            changed["ledger"]["last_evidence_finished_ms"] - 1
        )
        with self.assertRaisesRegex(broker.Refused, "mark_precedes_terminal_evidence"):
            pnl.value_portfolio(**changed)

    def test_pnl_exact_rational_and_inconsistent_cost_refusal(self):
        self.valuation_fixture()
        self.assertEqual(pnl.rational(fifo.exact(Fraction(-1, 19))), Fraction(-1, 19))
        changed = copy.deepcopy(self.valuation_inputs)
        changed["ledger"]["positions"][0]["cost_usdt"]["display"] = "0"
        with self.assertRaisesRegex(broker.Refused, "noncanonical_exact_value"):
            pnl.value_portfolio(**changed)
        changed = copy.deepcopy(self.valuation_inputs)
        changed["ledger"]["remaining_cost_usdt"] = fifo.exact(Fraction("18"))
        with self.assertRaisesRegex(broker.Refused, "remaining_cost_mismatch"):
            pnl.value_portfolio(**changed)

    def test_pnl_cli_replays_all_sources_and_renders_private_dashboard(self):
        self.valuation_fixture()
        target = self.root / "pnl.json"
        args = self.valuation_args + ["--output", str(target)]
        with patch.object(broker, "now_ms", return_value=self.valuation_inputs["now"]):
            self.assertEqual(pnl.main(args), 0)
            original = target.read_bytes()
            saved = broker.decode(original)
            self.assertEqual(saved["total_pnl_usdt"]["display"], "37.5")
            self.assertEqual(pnl.main(args), 2)
            self.assertEqual(target.read_bytes(), original)
            page = self.root / "pnl.html"
            html_args = self.valuation_args + ["--output", str(page), "--format", "html"]
            self.assertEqual(pnl.main(html_args), 0)
            content = page.read_text()
            self.assertIn("37.68 USDT", content)
            self.assertIn("-0.18 USDT", content)
            self.assertIn("계좌 연결은 운영자 진술에 의존", content)
            self.assertNotIn("<script", content)
            self.assertEqual(page.stat().st_mode & 0o777, 0o600)
            args = self.valuation_args.copy()
            args[args.index("--binding-sha256") + 1] = "0" * 64
            refused = self.root / "refused.json"
            self.assertEqual(pnl.main(args + ["--output", str(refused)]), 2)
            self.assertFalse(refused.exists())

    def test_pnl_render_refuses_unsafe_report(self):
        self.valuation_fixture()
        result = pnl.value_portfolio(**self.valuation_inputs)
        result["safe_to_submit"] = True
        with self.assertRaisesRegex(broker.Refused, "unsafe_performance_report"):
            center.render(self.valuation_inputs["audited"], performance=result)


if __name__ == "__main__":
    unittest.main()
