"""Replay a bounded, digest-pinned set of spot executions for offline FIFO review.

No broker requests, credentials, journal mutation or order approval.
A continuous balance chain is required; version 2 may supply opening lots.
"""

import argparse
import re
import sys
from collections import deque
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_spot_draft as live
from tools import binance_live_spot_evidence as evidence
from tools import binance_testnet_readonly as broker

MAX_ORDERS = 64
MAX_TRADES = 4096
MAX_OPENING_LOTS = 4096
MAX_FUNDING_EVENTS = 1024
FUNDING_ID = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
FILENAME = re.compile(r"[A-Za-z0-9_-]{1,100}\.json\Z")
REPORT_FIELDS = {
    "version",
    "mode",
    "account_ref",
    "plan_sha256",
    "ack_sha256",
    "ack_correlated",
    "started_ms",
    "finished_ms",
    "order",
    "trades",
    "trade_count",
    "totals",
    "order_trade_totals_match",
    "account_reads_equal",
    "baseline_sha256",
    "post_account",
    "all_symbol_open_orders_empty",
    "balance_comparison",
    "balance_deltas_independently_reconciled",
    "full_ledger_reconciled",
    "journal_updated",
    "safe_to_retry",
    "safe_to_submit",
    "live_automation_approved",
}
ORDER_FIELDS = {
    "symbol",
    "client_id",
    "order_id",
    "created_ms",
    "updated_ms",
    "status",
    "filled_qty",
    "cumulative_quote_qty",
    "full_ledger_reconciled",
    "safe_to_retry",
}


def require(condition, reason):
    broker.require(condition, reason)


def pinned_json(path, sha):
    raw = broker.read_evidence_bytes(path, broker.digest(sha))
    value = broker.decode(raw)
    require(isinstance(value, dict) and broker.canonical(value) == raw, "noncanonical_evidence")
    return value


def audit_order(report, plan, baseline, *, plan_sha, baseline_sha, ack=None, ack_sha=None):
    """Independently reconstruct the retained order totals and account balance comparison."""
    require(isinstance(report, dict) and set(report) == REPORT_FIELDS, "invalid_order_report")
    require(
        type(report["version"]) is int
        and report["version"] == 2
        and report["mode"] == "draft_live_spot_terminal_trade_evidence",
        "unsupported_order_report_version",
    )
    for name in (
        "order_trade_totals_match",
        "account_reads_equal",
        "all_symbol_open_orders_empty",
    ):
        require(report[name] is True, "missing_capture_observation")
    for name in (
        "balance_deltas_independently_reconciled",
        "full_ledger_reconciled",
        "journal_updated",
        "safe_to_retry",
        "safe_to_submit",
        "live_automation_approved",
    ):
        require(report[name] is False, "unsafe_report_flag")
    require(
        report["account_ref"] == plan["account_ref"]
        and report["plan_sha256"] == broker.digest(plan_sha)
        and report["baseline_sha256"] == broker.digest(baseline_sha),
        "order_report_binding_mismatch",
    )
    require(
        (ack is None) == (ack_sha is None)
        and report["ack_correlated"] is (ack is not None)
        and report["ack_sha256"] == ack_sha,
        "ack_binding_mismatch",
    )
    terms = live.order.normalize_terms(plan["terms"])
    balance.validate_baseline(baseline, plan, plan_sha)
    started = broker.integer(report["started_ms"], 1)
    finished = broker.integer(report["finished_ms"], started)
    require(finished - started <= broker.MAX_CAPTURE_MS, "capture_budget")
    observed = report["order"]
    require(isinstance(observed, dict) and set(observed) == ORDER_FIELDS, "invalid_order")
    require(
        observed["symbol"] == terms["symbol"]
        and observed["client_id"] == terms["client_id"]
        and observed["full_ledger_reconciled"] is False
        and observed["safe_to_retry"] is False,
        "order_identity_mismatch",
    )
    order_id = broker.integer(observed["order_id"])
    created = broker.integer(observed["created_ms"], 1, finished)
    updated = broker.integer(observed["updated_ms"], created, finished)
    require(
        plan["created_ms"] - broker.MAX_CLOCK_SKEW_MS
        <= created
        <= plan["expires_ms"] + 5000 + broker.MAX_CLOCK_SKEW_MS,
        "order_outside_plan_time",
    )
    require(baseline["finished_ms"] < started, "baseline_capture_overlap")
    if ack is not None:
        require(
            ack["order_id"] == order_id
            and abs(ack["transaction_ms"] - created) <= broker.MAX_CLOCK_SKEW_MS,
            "ack_order_mismatch",
        )
    status = broker.enum(observed["status"], evidence.TERMINAL)
    filled = broker.amount(observed["filled_qty"])
    quote = broker.amount(observed["cumulative_quote_qty"])
    require(
        filled == observed["filled_qty"] and quote == observed["cumulative_quote_qty"],
        "noncanonical_order_amount",
    )
    requested = Fraction(terms["quantity"])
    if status == "FILLED":
        require(Fraction(filled) == requested, "incomplete_filled_order")
    else:
        require(Fraction(filled) < requested, "invalid_terminal_quantity")
    if status == "REJECTED":
        require(filled == "0", "rejected_order_has_fills")
    require((filled == "0") == (quote == "0"), "inconsistent_quote")
    trades = broker.object_list(report["trades"], 999)
    require(broker.integer(report["trade_count"], 0, 999) == len(trades), "trade_count_mismatch")
    normalized = broker.normalize_trades(
        [
            {
                "symbol": terms["symbol"],
                "id": row["trade_id"],
                "orderId": row["order_id"],
                "price": row["price"],
                "qty": row["qty"],
                "quoteQty": row["quote_qty"],
                "commission": row["fee"],
                "commissionAsset": row["fee_asset"],
                "time": row["time_ms"],
                "isBuyer": row["buyer"],
                "isMaker": row["maker"],
            }
            for row in trades
        ],
        terms["symbol"],
        finished,
        999,
    )
    require(
        broker.canonical(normalized) == broker.canonical(trades),
        "noncanonical_trade_rows",
    )
    totals = evidence.totals(terms, observed, normalized)
    require(broker.canonical(totals) == broker.canonical(report["totals"]), "trade_totals_mismatch")
    after = balance.validate_account(report["post_account"], finished)
    comparison = balance.compare(
        baseline, after, observed, totals["net_asset_deltas"], observed_ms=finished
    )
    require(
        broker.canonical(comparison) == broker.canonical(report["balance_comparison"]),
        "balance_comparison_mismatch",
    )
    require(comparison["observed_balance_deltas_match"], "balance_deltas_mismatch")
    require(updated <= finished, "future_order_update")
    before = baseline["account"]
    require(
        all(row["locked"] == "0" for state in (before, after) for row in state["balances"]),
        "locked_assets_unsupported",
    )
    return {
        "account_ref": plan["account_ref"],
        "terms": terms,
        "order": observed,
        "trades": sorted(normalized, key=lambda row: (row["time_ms"], row["trade_id"])),
        "before": balance.amounts(before),
        "after": balance.amounts(after),
        "baseline_started_ms": baseline["started_ms"],
        "finished_ms": finished,
        "ack_correlated": ack is not None,
    }


def exact(value):
    """Return an exact rational plus a truncated eight-decimal display value."""
    value = Fraction(value)
    require(
        max(value.numerator.bit_length(), value.denominator.bit_length()) <= 4096,
        "accounting_precision_budget",
    )
    scaled = int(value * 10**8)
    return {
        "numerator": str(value.numerator),
        "denominator": str(value.denominator),
        "display": evidence.decimal_text(Fraction(scaled, 10**8)),
    }


def nonzero(holdings):
    return {asset: qty for asset, qty in holdings.items() if qty != 0}


def consume(lots, quantity):
    require(quantity > 0, "invalid_disposal_quantity")
    cost = Fraction(0)
    while quantity:
        require(bool(lots), "inventory_cost_basis_missing")
        available, unit_cost = lots[0]
        used = min(available, quantity)
        cost += used * unit_cost
        quantity -= used
        if used == available:
            lots.popleft()
        else:
            lots[0] = (available - used, unit_cost)
    return cost


def opening_inventory(value, account_ref, initial, first_ms):
    """Check operator-supplied FIFO cost lots against the first observed holdings."""
    require(
        isinstance(value, dict)
        and set(value) == {"version", "mode", "account_ref", "as_of_ms", "lots"}
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == "operator_supplied_opening_lots",
        "invalid_opening_inventory",
    )
    require(value["account_ref"] == account_ref, "opening_account_mismatch")
    require(
        broker.integer(value["as_of_ms"], 1) == first_ms,
        "opening_time_mismatch",
    )
    rows = broker.object_list(value["lots"], MAX_OPENING_LOTS)
    lots = {}
    quantities = {}
    cost = Fraction(0)
    previous_time = 0
    for index, row in enumerate(rows, 1):
        require(
            set(row) == {"sequence", "asset", "acquired_ms", "quantity", "cost_usdt"},
            "invalid_opening_lot",
        )
        require(broker.integer(row["sequence"], 1) == index, "opening_lot_sequence")
        stamp = broker.integer(row["acquired_ms"], 1, first_ms)
        require(stamp >= previous_time, "opening_lot_time_regressed")
        previous_time = stamp
        asset = broker.asset(row["asset"])
        require(asset != "USDT", "opening_quote_lot")
        for name in ("quantity", "cost_usdt"):
            require(
                broker.amount(row[name], positive=True) == row[name],
                "noncanonical_opening_amount",
            )
        quantity = Fraction(row["quantity"])
        lot_cost = Fraction(row["cost_usdt"])
        lots.setdefault(asset, deque()).append((quantity, lot_cost / quantity))
        quantities[asset] = quantities.get(asset, Fraction(0)) + quantity
        cost += lot_cost
    require(
        quantities == {asset: qty for asset, qty in initial.items() if asset != "USDT"},
        "opening_inventory_balance_mismatch",
    )
    exact(cost)
    return lots, cost


def funding_events(value, account_ref):
    """Validate declared USDT cash movements; do not infer missing movements."""
    if value is None:
        return []
    require(
        isinstance(value, dict)
        and set(value) == {"version", "mode", "account_ref", "events"}
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == "operator_asserted_usdt_cash_flows",
        "invalid_funding_evidence",
    )
    require(value["account_ref"] == account_ref, "funding_account_mismatch")
    rows = broker.object_list(value["events"], MAX_FUNDING_EVENTS)
    require(bool(rows), "empty_funding_events")
    previous_ms = 0
    seen = set()
    for index, row in enumerate(rows, 1):
        require(
            set(row) == {"sequence", "event_id", "time_ms", "kind", "amount_usdt"},
            "invalid_funding_event",
        )
        require(broker.integer(row["sequence"], 1) == index, "funding_event_sequence")
        identifier = row["event_id"]
        require(
            isinstance(identifier, str) and FUNDING_ID.fullmatch(identifier),
            "invalid_funding_event_id",
        )
        require(identifier not in seen, "duplicate_funding_event")
        seen.add(identifier)
        stamp = broker.integer(row["time_ms"], 1)
        require(stamp >= previous_ms, "funding_time_regressed")
        previous_ms = stamp
        broker.enum(row["kind"], ("deposit", "withdrawal"))
        require(
            broker.amount(row["amount_usdt"], positive=True) == row["amount_usdt"],
            "noncanonical_funding_amount",
        )
    return rows


def replay(orders, account_ref, *, opening=None, funding=None):
    """FIFO accounting for a restricted closed set of balance-matched orders."""
    broker.digest(account_ref)
    require(isinstance(orders, list) and 1 <= len(orders) <= MAX_ORDERS, "invalid_order_count")
    events = funding_events(funding, account_ref)
    pending = deque(events)
    deposited = Fraction(0)
    withdrawn = Fraction(0)
    movements = []
    initial = nonzero(orders[0]["before"])
    cash = initial.get("USDT", Fraction(0))
    require(cash >= 0, "invalid_opening_cash")
    if opening is None:
        require(set(initial) == {"USDT"} and cash > 0, "cash_only_origin_required")
        lots, opening_cost = {}, Fraction(0)
    else:
        lots, opening_cost = opening_inventory(
            opening, account_ref, initial, orders[0]["baseline_started_ms"]
        )
    initial_cash = cash
    initial_basis = initial_cash + opening_cost
    require(initial_basis > 0, "nonpositive_initial_cost_basis")
    seen_clients, seen_orders, seen_trades = set(), set(), set()
    previous = initial
    previous_end = None
    realized = Fraction(0)
    summaries = []
    trade_count = 0
    all_acks = True
    fees = {}
    realized_by_asset = {}
    third_asset_fee_cost = {}
    for item in orders:
        require(item["account_ref"] == account_ref, "account_binding_mismatch")
        require(
            previous_end is None or item["baseline_started_ms"] >= previous_end,
            "overlapping_or_reordered_orders",
        )
        # A movement must be strictly between two retained observation intervals.
        # Never assign an unexplained trade-time balance change to funding.
        while pending and pending[0]["time_ms"] <= item["baseline_started_ms"]:
            event = pending.popleft()
            require(
                previous_end is not None
                and previous_end < event["time_ms"] < item["baseline_started_ms"],
                "funding_outside_observation_gap",
            )
            amount = Fraction(event["amount_usdt"])
            if event["kind"] == "deposit":
                cash += amount
                deposited += amount
            else:
                require(amount <= cash, "funding_withdrawal_exceeds_cash")
                cash -= amount
                withdrawn += amount
            previous = nonzero({**previous, "USDT": cash})
            movements.append({**event, "before_order_client_id": item["terms"]["client_id"]})
        require(nonzero(item["before"]) == previous, "balance_chain_discontinuity")
        terms, observed = item["terms"], item["order"]
        asset = terms["base"]
        symbol = terms["symbol"]
        client_id = terms["client_id"]
        order_key = (symbol, observed["order_id"])
        require(client_id not in seen_clients and order_key not in seen_orders, "duplicate_order")
        seen_clients.add(client_id)
        seen_orders.add(order_key)
        all_acks = all_acks and item["ack_correlated"]
        inventory = lots.setdefault(asset, deque())
        order_pnl = Fraction(0)
        for trade in item["trades"]:
            key = (symbol, trade["trade_id"])
            require(key not in seen_trades, "duplicate_trade")
            seen_trades.add(key)
            trade_count += 1
            require(trade_count <= MAX_TRADES, "trade_budget_exceeded")
            qty = Fraction(trade["qty"])
            quote = Fraction(trade["quote_qty"])
            fee = Fraction(trade["fee"])
            fee_asset = trade["fee_asset"]
            if fee and fee_asset not in (asset, "USDT"):
                require(opening is not None, "third_asset_fee_unsupported")
                # Carrying-cost expense, not market valuation or tax accounting.
                fee_inventory = lots.get(fee_asset)
                require(bool(fee_inventory), "third_asset_fee_cost_basis_missing")
                carrying_cost = consume(fee_inventory, fee)
                order_pnl -= carrying_cost
                third_asset_fee_cost[fee_asset] = (
                    third_asset_fee_cost.get(fee_asset, Fraction(0)) + carrying_cost
                )
            if fee:
                fees[fee_asset] = fees.get(fee_asset, Fraction(0)) + fee
            base_fee = fee if fee_asset == asset else Fraction(0)
            quote_fee = fee if fee_asset == "USDT" else Fraction(0)
            if trade["buyer"]:
                acquired = qty - base_fee
                cost = quote + quote_fee
                require(acquired > 0 and cost <= cash, "invalid_buy_cash_or_quantity")
                inventory.append((acquired, cost / acquired))
                cash -= cost
            else:
                proceeds = quote - quote_fee
                require(proceeds >= 0, "negative_sell_proceeds")
                order_pnl += proceeds - consume(inventory, qty + base_fee)
                cash += proceeds
        realized += order_pnl
        realized_by_asset[asset] = realized_by_asset.get(asset, Fraction(0)) + order_pnl
        exact(realized)
        expected = {"USDT": cash}
        for name, entries in lots.items():
            expected[name] = sum((qty for qty, _ in entries), Fraction(0))
        previous = nonzero(item["after"])
        require(nonzero(expected) == previous, "fifo_inventory_balance_mismatch")
        previous_end = item["finished_ms"]
        summaries.append(
            {
                "symbol": symbol,
                "client_id": client_id,
                "order_id": observed["order_id"],
                "side": terms["side"],
                "fill_count": len(item["trades"]),
                "fifo_realized_pnl_usdt": exact(order_pnl),
            }
        )
    require(not pending, "funding_outside_observation_gap")
    net_funding = deposited - withdrawn
    positions = []
    for asset, entries in sorted(lots.items()):
        if not entries:
            continue
        quantity = sum((qty for qty, _ in entries), Fraction(0))
        cost = sum((qty * basis for qty, basis in entries), Fraction(0))
        positions.append({"asset": asset, "quantity": exact(quantity), "cost_usdt": exact(cost)})
    remaining_cost = sum(
        (qty * basis for entries in lots.values() for qty, basis in entries), Fraction(0)
    )
    require(
        cash + remaining_cost - initial_basis - net_funding == realized,
        "cash_cost_pnl_identity_mismatch",
    )
    return {
        "version": 1,
        "mode": "offline_spot_fifo_review",
        "account_ref": account_ref,
        "order_count": len(orders),
        "trade_count": trade_count,
        "first_baseline_started_ms": orders[0]["baseline_started_ms"],
        "last_evidence_finished_ms": previous_end,
        "initial_cash_usdt": exact(initial_cash),
        "opening_inventory_cost_usdt": exact(opening_cost),
        "initial_cost_basis_usdt": exact(initial_basis),
        "origin": "cash_only" if opening is None else "operator_supplied_opening_lots",
        "opening_cost_basis_authenticated": False,
        "third_asset_fee_accounting": (
            "unsupported" if opening is None else "fifo_carrying_cost_expense"
        ),
        "third_asset_fee_cost_usdt": {
            asset: exact(value) for asset, value in sorted(third_asset_fee_cost.items())
        },
        "ending_cash_usdt": exact(cash),
        "funding_event_count": len(movements),
        "funding_events": movements,
        "deposited_usdt": exact(deposited),
        "withdrawn_usdt": exact(withdrawn),
        "net_funding_usdt": exact(net_funding),
        "asserted_cash_flows_match_observed_gaps": funding is not None,
        "fifo_realized_pnl_usdt": exact(realized),
        "remaining_cost_usdt": exact(remaining_cost),
        "fees_by_asset": {asset: exact(value) for asset, value in sorted(fees.items())},
        "realized_by_asset_usdt": {
            asset: exact(value) for asset, value in sorted(realized_by_asset.items())
        },
        "positions": positions,
        "orders": summaries,
        "all_ack_files_correlated": all_acks,
        "balance_chain_matches": True,
        "cash_cost_pnl_identity_matches": True,
        "source_authentication_verified": False,
        "complete_account_history_verified": False,
        "funding_flows_verified": False,
        "actual_realized_profit_verified": False,
        "unrealized_pnl_computed": False,
        "tax_accounting_verified": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "automatic_strategy_promotion": False,
    }


def read_manifest(path, sha):
    path = Path(path)
    manifest = pinned_json(path, sha)
    fields = {"version", "mode", "account_ref", "orders"}
    require(
        type(manifest["version"]) is int
        and manifest["version"] in (1, 2, 3)
        and manifest["mode"] == "offline_spot_fifo_manifest",
        "invalid_fifo_manifest",
    )
    extended = manifest["version"] >= 2
    with_funding = manifest["version"] == 3
    if extended:
        fields.add("opening")
    if with_funding:
        fields.add("funding")
    require(set(manifest) == fields, "invalid_fifo_manifest")
    account_ref = broker.digest(manifest["account_ref"])
    entries = broker.object_list(manifest["orders"], MAX_ORDERS)
    require(bool(entries), "empty_fifo_manifest")
    used = {path.name}
    opening = None
    opening_sha = None
    if extended and (not with_funding or manifest["opening"] is not None):
        ref = manifest["opening"]
        require(isinstance(ref, dict) and set(ref) == {"file", "sha256"}, "invalid_reference")
        name = ref["file"]
        require(
            isinstance(name, str) and FILENAME.fullmatch(name) and name not in used,
            "unsafe_or_duplicate_file",
        )
        used.add(name)
        opening_sha = broker.digest(ref["sha256"])
        opening = pinned_json(path.parent / name, opening_sha)
    funding = None
    funding_sha = None
    if with_funding:
        ref = manifest["funding"]
        require(isinstance(ref, dict) and set(ref) == {"file", "sha256"}, "invalid_reference")
        name = ref["file"]
        require(
            isinstance(name, str) and FILENAME.fullmatch(name) and name not in used,
            "unsafe_or_duplicate_file",
        )
        used.add(name)
        funding_sha = broker.digest(ref["sha256"])
        funding = pinned_json(path.parent / name, funding_sha)
    orders = []
    trade_count = 0
    for entry in entries:
        require(set(entry) == {"plan", "baseline", "evidence", "ack"}, "invalid_manifest_entry")
        refs = {}
        for key in ("plan", "baseline", "evidence", "ack"):
            ref = entry[key]
            if key == "ack" and ref is None:
                refs[key] = None
                continue
            require(isinstance(ref, dict) and set(ref) == {"file", "sha256"}, "invalid_reference")
            name = ref["file"]
            require(
                isinstance(name, str) and FILENAME.fullmatch(name) and name not in used,
                "unsafe_or_duplicate_file",
            )
            used.add(name)
            refs[key] = (path.parent / name, broker.digest(ref["sha256"]))
        plan_path, plan_sha = refs["plan"]
        baseline_path, baseline_sha = refs["baseline"]
        report_path, report_sha = refs["evidence"]
        plan = live.read_plan(plan_path, plan_sha)
        before = balance.read_baseline(baseline_path, baseline_sha, plan, plan_sha)
        report = pinned_json(report_path, report_sha)
        trade_count += broker.integer(report["trade_count"], 0, 999)
        require(trade_count <= MAX_TRADES, "trade_budget_exceeded")
        ack = None
        ack_sha = None
        if refs["ack"] is not None:
            ack_path, ack_sha = refs["ack"]
            ack = evidence.read_ack(ack_path, ack_sha, plan, plan_sha)
        orders.append(
            audit_order(
                report,
                plan,
                before,
                plan_sha=plan_sha,
                baseline_sha=baseline_sha,
                ack=ack,
                ack_sha=ack_sha,
            )
        )
    result = replay(orders, account_ref, opening=opening, funding=funding)
    result["manifest_sha256"] = sha
    result["opening_sha256"] = opening_sha
    result["funding_sha256"] = funding_sha
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        target = broker.preflight_destination(args.output)
        result = read_manifest(args.manifest, args.expected_manifest_sha256)
        digest = broker.publish(target, result)
        print(broker.canonical({"review_sha256": digest, **result}).decode("ascii"))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        print("Offline FIFO review refused incomplete or inconsistent evidence.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
