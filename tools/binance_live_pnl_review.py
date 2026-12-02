"""Combine independently replayed FIFO evidence and retained spot risk observations.

Offline and read-only. Account references are key-derived, so a separately
pinned operator assertion is required to associate different key identities.
Matching balances and arithmetic never establish authenticated profit.
"""

import argparse
import os
import sys
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_control_center as center
from tools import binance_live_fifo_review as fifo
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk

BINDING_FIELDS = {
    "version",
    "mode",
    "fifo_account_ref",
    "readonly_account_ref",
    "manifest_sha256",
    "capture_sha256",
}


def require(condition, reason):
    broker.require(condition, reason)


def rational(value):
    require(
        isinstance(value, dict) and set(value) == {"numerator", "denominator", "display"},
        "invalid_exact_value",
    )
    for name in ("numerator", "denominator"):
        require(
            isinstance(value[name], str) and 1 <= len(value[name]) <= 1235,
            "invalid_rational_size",
        )
    result = Fraction(int(value["numerator"]), int(value["denominator"]))
    require(fifo.exact(result) == value, "noncanonical_exact_value")
    return result


def validate_binding(binding, ledger, state, manifest_sha, capture_sha):
    require(
        isinstance(binding, dict)
        and set(binding) == BINDING_FIELDS
        and type(binding["version"]) is int
        and binding["version"] == 1
        and binding["mode"] == "operator_asserted_spot_account_binding",
        "invalid_account_binding",
    )
    require(
        binding["fifo_account_ref"] == broker.digest(ledger["account_ref"])
        and binding["readonly_account_ref"] == broker.digest(state["account_ref"])
        and binding["manifest_sha256"] == broker.digest(manifest_sha)
        and binding["capture_sha256"] == broker.digest(capture_sha),
        "account_binding_mismatch",
    )


def value_portfolio(ledger, receipt, policy, audited, binding, *, manifest_sha, capture_sha, now):
    """Value the reviewed inventory at the retained capture, not today's market."""
    require(
        ledger["mode"] == "offline_spot_fifo_review"
        and ledger["balance_chain_matches"] is True
        and ledger["cash_cost_pnl_identity_matches"] is True
        and ledger["safe_to_submit"] is False
        and ledger["actual_realized_profit_verified"] is False
        and audited["mode"] == "offline_live_spot_control_center"
        and audited["review_recomputed"] is True
        and audited["safe_to_submit"] is False
        and audited["current_account_verified"] is False,
        "unreviewed_input",
    )
    state = receipt["state"]
    validate_binding(binding, ledger, state, manifest_sha, capture_sha)
    require(
        audited["account_ref"] == state["account_ref"]
        and ledger.get("manifest_sha256") == manifest_sha,
        "review_binding_mismatch",
    )
    finish = broker.integer(ledger["last_evidence_finished_ms"], 1)
    start = broker.integer(receipt["started_ms"], finish)
    observed = broker.integer(receipt["finished_ms"], start)
    evaluated = broker.integer(audited["as_of_ms"], observed, broker.integer(now, 1))
    prices = risk.state_check(state, policy, evaluated)
    require(
        all(row["observed_ms"] >= finish for row in state["marks"]),
        "mark_precedes_terminal_evidence",
    )
    require(
        all(row["locked"] == "0" for row in state["balances"]),
        "locked_assets_unsupported",
    )
    expected_cash = rational(ledger["ending_cash_usdt"])
    initial_cash = rational(ledger["initial_cash_usdt"])
    opening_cost = rational(ledger["opening_inventory_cost_usdt"])
    initial_basis = rational(ledger["initial_cost_basis_usdt"])
    realized = rational(ledger["fifo_realized_pnl_usdt"])
    require(
        initial_cash >= 0
        and expected_cash >= 0
        and opening_cost >= 0
        and initial_basis == initial_cash + opening_cost
        and initial_basis > 0,
        "invalid_initial_cost_basis",
    )
    origin = broker.enum(ledger["origin"], ("cash_only", "operator_supplied_opening_lots"))
    require(ledger["opening_cost_basis_authenticated"] is False, "unsafe_opening_cost_flag")
    if origin == "cash_only":
        require(opening_cost == 0 and ledger["opening_sha256"] is None, "invalid_cash_only_origin")
        require(
            ledger["third_asset_fee_accounting"] == "unsupported"
            and not ledger["third_asset_fee_cost_usdt"],
            "unexpected_third_asset_fees",
        )
    else:
        broker.digest(ledger["opening_sha256"])
        require(
            ledger["third_asset_fee_accounting"] == "fifo_carrying_cost_expense",
            "unsupported_fee_accounting",
        )
    deposited = rational(ledger["deposited_usdt"])
    withdrawn = rational(ledger["withdrawn_usdt"])
    net_funding = rational(ledger["net_funding_usdt"])
    funding_count = broker.integer(ledger["funding_event_count"], 0, fifo.MAX_FUNDING_EVENTS)
    require(
        deposited >= 0 and withdrawn >= 0 and net_funding == deposited - withdrawn,
        "invalid_funding_totals",
    )
    require(ledger["funding_flows_verified"] is False, "unsafe_funding_flag")
    if funding_count:
        broker.digest(ledger["funding_sha256"])
        require(
            ledger["asserted_cash_flows_match_observed_gaps"] is True
            and deposited + withdrawn > 0,
            "unreviewed_funding",
        )
    else:
        require(
            ledger["funding_sha256"] is None
            and ledger["asserted_cash_flows_match_observed_gaps"] is False
            and deposited == withdrawn == 0,
            "unexpected_funding",
        )
    expected = {"USDT": expected_cash}
    positions = []
    total_market = Fraction(0)
    total_cost = Fraction(0)
    for row in ledger["positions"]:
        asset = broker.asset(row["asset"])
        require(asset not in expected and asset in prices, "unmatched_position_mark")
        quantity = rational(row["quantity"])
        cost = rational(row["cost_usdt"])
        require(quantity > 0 and cost > 0, "invalid_position")
        expected[asset] = quantity
        price = prices[asset]
        market = quantity * price
        total_cost += cost
        total_market += market
        positions.append(
            {
                "asset": asset,
                "quantity": fifo.exact(quantity),
                "cost_usdt": fifo.exact(cost),
                "mark_usdt": fifo.exact(price),
                "estimated_value_usdt": fifo.exact(market),
                "unrealized_pnl_usdt": fifo.exact(market - cost),
            }
        )
    observed_balances = {
        row["asset"]: Fraction(row["free"]) + Fraction(row["locked"]) for row in state["balances"]
    }
    require(
        fifo.nonzero(expected) == fifo.nonzero(observed_balances),
        "valuation_balance_mismatch",
    )
    require(
        total_cost == rational(ledger["remaining_cost_usdt"]),
        "remaining_cost_mismatch",
    )
    unrealized = total_market - total_cost
    equity = expected_cash + total_market
    total = realized + unrealized
    require(equity - initial_basis - net_funding == total, "valuation_pnl_identity_mismatch")
    return_basis = "initial_cash" if origin == "cash_only" else "opening_cost_basis"
    return_pct = None
    if funding_count:
        # Without marked equity at the time of each flow, no period return is defensible.
        return_basis = "unavailable_external_cash_flows"
    else:
        return_pct = fifo.exact(total * 100 / initial_basis)
    return {
        "version": 1,
        "mode": "offline_spot_pnl_review",
        "status": audited["status"],
        "fifo_account_ref": ledger["account_ref"],
        "readonly_account_ref": state["account_ref"],
        "as_of_ms": evaluated,
        "last_evidence_finished_ms": finish,
        "manifest_sha256": manifest_sha,
        "capture_sha256": capture_sha,
        "initial_cash_usdt": fifo.exact(initial_cash),
        "opening_inventory_cost_usdt": fifo.exact(opening_cost),
        "initial_cost_basis_usdt": fifo.exact(initial_basis),
        "origin": origin,
        "opening_sha256": ledger["opening_sha256"],
        "opening_cost_basis_authenticated": False,
        "third_asset_fee_accounting": ledger["third_asset_fee_accounting"],
        "third_asset_fee_cost_usdt": ledger["third_asset_fee_cost_usdt"],
        "ending_cash_usdt": fifo.exact(expected_cash),
        "funding_event_count": funding_count,
        "funding_sha256": ledger["funding_sha256"],
        "deposited_usdt": fifo.exact(deposited),
        "withdrawn_usdt": fifo.exact(withdrawn),
        "net_funding_usdt": fifo.exact(net_funding),
        "asserted_cash_flows_match_observed_gaps": funding_count > 0,
        "estimated_equity_usdt": fifo.exact(equity),
        "remaining_cost_usdt": fifo.exact(total_cost),
        "fifo_realized_pnl_usdt": fifo.exact(realized),
        "unrealized_pnl_usdt": fifo.exact(unrealized),
        "total_pnl_usdt": fifo.exact(total),
        "indicative_total_return_pct": return_pct,
        "return_basis": return_basis,
        "period_return_verified": False,
        "positions": positions,
        "fees_by_asset": ledger["fees_by_asset"],
        "order_count": ledger["order_count"],
        "trade_count": ledger["trade_count"],
        "unresolved_orders_at_capture": state["unresolved_orders"],
        "balance_quantities_match": True,
        "valuation_pnl_identity_matches": True,
        "operator_asserted_account_binding": True,
        "same_broker_account_authenticated": False,
        "complete_account_history_verified": False,
        "funding_flows_verified": False,
        "actual_profit_verified": False,
        "future_exit_costs_included": False,
        "tax_accounting_verified": False,
        "market_price_executable": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
    }


def write_html(target, page):
    raw = page.encode("utf-8")
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "capture", "policy", "baseline", "binding", "archive", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("manifest", "capture", "policy", "baseline", "binding"):
        parser.add_argument("--" + name + "-sha256", required=True)
    parser.add_argument("--format", choices=("json", "html"), default="json")
    args = parser.parse_args(argv)
    try:
        target = broker.preflight_destination(args.output)
        source = center.archive.existing_archive(args.archive)
        reserved = {
            Path(str(source) + suffix)
            for suffix in ("", "-wal", "-shm", "-journal", ".STOP", ".owner")
        }
        require(target not in reserved, "output_path_conflict")
        ledger = fifo.read_manifest(args.manifest, args.manifest_sha256)
        receipt = risk.read_pinned(args.capture, args.capture_sha256)
        policy = risk.policy_check(risk.read_pinned(args.policy, args.policy_sha256))
        baseline = risk.read_pinned(args.baseline, args.baseline_sha256)
        binding = fifo.pinned_json(args.binding, args.binding_sha256)
        now = broker.now_ms()
        window = center.retained_window(source, receipt, policy)
        audited = center.audit_capture(
            receipt,
            policy,
            baseline,
            window,
            policy_sha=args.policy_sha256,
            baseline_sha=args.baseline_sha256,
            now=now,
        )
        result = value_portfolio(
            ledger,
            receipt,
            policy,
            audited,
            binding,
            manifest_sha=args.manifest_sha256,
            capture_sha=args.capture_sha256,
            now=now,
        )
        result["binding_sha256"] = args.binding_sha256
        if args.format == "html":
            write_html(target, center.render(audited, performance=result))
        else:
            broker.publish(target, result)
        print(
            broker.canonical(
                {
                    "status": result["status"],
                    "balance_quantities_match": True,
                    "actual_profit_verified": False,
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        print("Offline PnL review refused incomplete or inconsistent evidence.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
