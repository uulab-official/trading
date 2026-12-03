"""Read-only, order-scoped production Spot execution evidence for the draft adapter.

No order mutations, automatic journal reconciliation or permission to trade.
"""

import argparse
import os
import stat
import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker

TERMINAL = frozenset(("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED"))
SCALE = 10**18


def require(condition, reason):
    broker.require(condition, reason)


def decimal_text(value):
    """Exact finite decimal output; no floating point or ambient Decimal context."""
    scaled = Fraction(value) * SCALE
    require(scaled.denominator == 1, "decimal_scale_exceeded")
    number = scaled.numerator
    sign = "-" if number < 0 else ""
    whole, fraction = divmod(abs(number), SCALE)
    return sign + str(whole) + (("." + f"{fraction:018d}".rstrip("0")) if fraction else "")


def totals(terms, observed, trades):
    require(observed["status"] in TERMINAL, "order_not_terminal")
    quantities = Fraction(0)
    quote = Fraction(0)
    fees = {}
    movements = {}
    buy = terms["side"] == "BUY"
    limit = Fraction(terms["price"])
    for trade in trades:
        require(trade["order_id"] == observed["order_id"], "trade_order_mismatch")
        require(trade["buyer"] is buy, "trade_side_mismatch")
        require(
            observed["created_ms"] <= trade["time_ms"] <= observed["updated_ms"],
            "trade_time_outside_order",
        )
        price = Fraction(trade["price"])
        require(price <= limit if buy else price >= limit, "fill_price_outside_limit")
        quantities += Fraction(trade["qty"])
        quote += Fraction(trade["quote_qty"])
        fee_asset = trade["fee_asset"]
        fees[fee_asset] = fees.get(fee_asset, Fraction(0)) + Fraction(trade["fee"])
    require(
        quantities == Fraction(observed["filled_qty"])
        and quote == Fraction(observed["cumulative_quote_qty"]),
        "trade_totals_do_not_match_order",
    )
    require(quantities <= Fraction(terms["quantity"]), "overfilled_order")
    if buy:
        require(quote <= Fraction(terms["max_notional"]), "gross_notional_exceeded")
    movements[terms["base"]] = quantities if buy else -quantities
    movements[terms["quote"]] = -quote if buy else quote
    for asset, fee in fees.items():
        movements[asset] = movements.get(asset, Fraction(0)) - fee
    return {
        "filled_quantity": decimal_text(quantities),
        "gross_quote": decimal_text(quote),
        "fees_by_asset": {asset: decimal_text(value) for asset, value in sorted(fees.items())},
        "net_asset_deltas": {
            asset: decimal_text(value) for asset, value in sorted(movements.items())
        },
    }


def read_ack(path, digest, plan, plan_sha):
    raw = broker.read_evidence_bytes(path, broker.digest(digest))
    receipt = broker.decode(raw)
    require(broker.canonical(receipt) == raw, "noncanonical_ack")
    require(
        type(receipt["version"]) is int
        and receipt["version"] == 1
        and receipt["mode"] == "draft_live_spot_ioc_ack"
        and receipt["real_money_order_acknowledged"] is True
        and receipt["plan_sha256"] == plan_sha
        and receipt["account_ref"] == plan["account_ref"]
        and receipt["safe_to_retry"] is False
        and receipt["fill_verified"] is False
        and receipt["full_ledger_reconciled"] is False,
        "invalid_ack_binding",
    )
    ack = receipt["ack"]
    require(
        ack["symbol"] == plan["terms"]["symbol"] and ack["client_id"] == plan["terms"]["client_id"],
        "invalid_ack_identity",
    )
    broker.integer(ack["order_id"])
    broker.integer(ack["transaction_ms"], plan["created_ms"] - broker.MAX_CLOCK_SKEW_MS)
    return ack


def capture(
    client,
    *,
    plan_path,
    plan_sha256,
    journal_path,
    ack_path=None,
    ack_sha256=None,
    baseline_path=None,
    baseline_sha256=None,
):
    """Match terminal order and fills twice, without altering the local intent."""
    plan = live.read_plan(plan_path, plan_sha256)
    terms = plan["terms"]
    require((ack_path is None) == (ack_sha256 is None), "incomplete_ack_reference")
    ack = None if ack_path is None else read_ack(ack_path, ack_sha256, plan, plan_sha256)
    require((baseline_path is None) == (baseline_sha256 is None), "incomplete_baseline_reference")
    baseline = (
        None
        if baseline_path is None
        else balance.read_baseline(baseline_path, baseline_sha256, plan, plan_sha256)
    )
    info = Path(journal_path).lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_journal")
    journal = live.order.OrderIntentJournal.open_existing_readonly(journal_path)
    integrity = journal.audit_integrity()
    intent = journal.get(terms["client_id"])
    require(
        integrity["intent_count"] == 1
        and integrity["unresolved_count"] == 1
        and intent is not None
        and intent["status"] == "uncertain"
        and intent["symbol"] == terms["base"] + "/USDT"
        and intent["side"] == terms["side"].lower()
        and Fraction(intent["quantity"]) == Fraction(terms["quantity"]),
        "unmatched_or_missing_order_intent",
    )
    began = client.check_clock()

    def budget():
        now = broker.integer(client.clock(), began)
        require(now - began <= broker.MAX_CAPTURE_MS, "capture_budget")
        return now

    def observe():
        budget()
        account = client.account()
        require(account["account_ref"] == plan["account_ref"], "account_binding_mismatch")
        budget()
        observed = client.query_order(terms)
        if baseline is not None:
            require(client._request("GET", "/api/v3/openOrders") == [], "existing_open_orders")
            budget()
        require(observed["status"] in TERMINAL, "order_not_terminal")
        require(
            plan["created_ms"] - broker.MAX_CLOCK_SKEW_MS
            <= observed["created_ms"]
            <= plan["expires_ms"] + 5000 + broker.MAX_CLOCK_SKEW_MS,
            "order_outside_plan_time",
        )
        if ack is not None:
            require(ack["order_id"] == observed["order_id"], "ack_order_mismatch")
            require(
                abs(ack["transaction_ms"] - observed["created_ms"]) <= broker.MAX_CLOCK_SKEW_MS,
                "ack_time_mismatch",
            )
        budget()
        trades = client.order_trades(terms, observed["order_id"])
        budget()
        return account, observed, trades

    first = observe()
    second = observe()
    finished = client.check_clock()
    require(0 <= finished - began <= broker.MAX_CAPTURE_MS, "capture_budget")
    require(first == second, "observations_changed_during_capture")
    require(
        journal.audit_integrity() == integrity and journal.get(terms["client_id"]) == intent,
        "journal_changed_during_capture",
    )
    require(live.read_plan(plan_path, plan_sha256) == plan, "plan_changed_during_capture")
    if ack is not None:
        require(
            read_ack(ack_path, ack_sha256, plan, plan_sha256) == ack,
            "ack_changed_during_capture",
        )
    account, observed, trades = second
    result = totals(terms, observed, trades)
    comparison = None
    if baseline is not None:
        require(
            balance.read_baseline(baseline_path, baseline_sha256, plan, plan_sha256) == baseline,
            "baseline_changed_during_capture",
        )
        comparison = balance.compare(
            baseline, account, observed, result["net_asset_deltas"], observed_ms=finished
        )
    return {
        "version": 2,
        "mode": "draft_live_spot_terminal_trade_evidence",
        "account_ref": plan["account_ref"],
        "plan_sha256": plan_sha256,
        "ack_sha256": ack_sha256,
        "ack_correlated": ack is not None,
        "started_ms": began,
        "finished_ms": finished,
        "order": observed,
        "trades": trades,
        "trade_count": len(trades),
        "totals": result,
        "order_trade_totals_match": True,
        "account_reads_equal": True,
        "baseline_sha256": baseline_sha256,
        "post_account": account if baseline is not None else None,
        "all_symbol_open_orders_empty": True if baseline is not None else None,
        "balance_comparison": comparison,
        "balance_deltas_independently_reconciled": False,
        "full_ledger_reconciled": False,
        "journal_updated": False,
        "safe_to_retry": False,
        "safe_to_submit": False,
        "live_automation_approved": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live-readonly", required=True, action="store_true")
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--ack", type=Path)
    parser.add_argument("--ack-sha256")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--baseline-sha256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        destination = broker.preflight_destination(args.output)
        journal_path = args.journal.resolve(strict=True)
        reserved = {
            Path(str(journal_path) + suffix) for suffix in ("", "-wal", "-shm", "-journal", ".STOP")
        }
        require(destination not in reserved, "output_path_conflict")
        client = live.ReadOnlyEvidenceClient(
            os.environ.get("BINANCE_LIVE_API_KEY"), os.environ.get("BINANCE_LIVE_API_SECRET")
        )
        report = capture(
            client,
            plan_path=args.plan,
            plan_sha256=args.plan_sha256,
            journal_path=args.journal,
            ack_path=args.ack,
            ack_sha256=args.ack_sha256,
            baseline_path=args.baseline,
            baseline_sha256=args.baseline_sha256,
        )
        digest = broker.publish(destination, report)
        print(
            broker.canonical(
                {
                    "evidence_sha256": digest,
                    "order_trade_totals_match": True,
                    "trade_count": report["trade_count"],
                    "observed_balance_deltas_match": (
                        None
                        if report["balance_comparison"] is None
                        else report["balance_comparison"]["observed_balance_deltas_match"]
                    ),
                    "full_ledger_reconciled": False,
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        comparison = report["balance_comparison"]
        if comparison is not None and not comparison["observed_balance_deltas_match"]:
            return 3
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Read-only execution evidence refused; do not retry the order.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
