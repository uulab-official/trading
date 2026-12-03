"""Draft read-only account and timestamped market-mark capture for spot risk review.

No orders, portfolio mutations, automatic approval or background execution.
Funding-adjusted equity baselines are supplied and independently pinned by the operator.
"""

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk

MAX_ASSETS = 16
PUBLIC_HOST = "https://data-api.binance.vision"
READONLY_PERMISSIONS = {**live.PERMISSIONS, "enableSpotAndMarginTrading": False}
READONLY_ROUTES = frozenset(
    ("/api/v3/time", "/api/v3/account", "/api/v3/openOrders", "/sapi/v1/account/apiRestrictions")
)


def require(condition, reason):
    broker.require(condition, reason)


def baseline_check(value, account_ref, now):
    require(
        isinstance(value, dict)
        and set(value)
        == {
            "version",
            "mode",
            "account_ref",
            "utc_day",
            "as_of_ms",
            "day_start_equity",
            "peak_equity",
        }
        and type(value["version"]) is int
        and value["version"] == 1
        and value["mode"] == "operator_supplied_equity_baseline",
        "invalid_equity_baseline",
    )
    require(value["account_ref"] == broker.digest(account_ref), "baseline_account_mismatch")
    stamp = broker.integer(value["as_of_ms"], 1, now)
    require(
        value["utc_day"] == risk.utc_day(stamp) == risk.utc_day(now),
        "baseline_day_mismatch",
    )
    day = risk.decimal_amount(value["day_start_equity"], positive=True)
    peak = risk.decimal_amount(value["peak_equity"], positive=True)
    require(peak >= day, "peak_below_day_start")
    return value


class ReadOnlyClient(live.ReadOnlyEvidenceClient):
    """Hard transport boundary: even inherited submit methods cannot issue POSTs."""

    def _request(self, method, route, params=None):
        require(method == "GET" and route in READONLY_ROUTES, "readonly_route_refused")
        return super()._request(method, route, params)


class PublicMarks:
    """Credential-free GET of a timestamped recent trade, not an executable quote."""

    def __init__(self, *, opener=None):
        self.opener = opener or build_opener(ProxyHandler({}), broker.NoRedirect())

    def mark(self, asset, *, now, max_age_ms):
        asset = broker.asset(asset)
        require(asset != "USDT", "quote_asset_mark")
        query = urlencode({"symbol": broker.symbol(asset + "USDT"), "limit": 1})
        request = Request(
            PUBLIC_HOST + "/api/v3/trades?" + query,
            headers={"Accept": "application/json"},
            method="GET",
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                require(response.status == 200, "market_http_refused")
                raw = response.read(broker.MAX_RESPONSE + 1)
            require(0 < len(raw) <= broker.MAX_RESPONSE, "invalid_market_response_size")
            rows = broker.object_list(broker.decode(raw), 1)
            require(len(rows) == 1, "missing_recent_trade")
            row = rows[0]
            broker.integer(row["id"])
            price = broker.amount(row["price"], positive=True)
            broker.amount(row["qty"], positive=True)
            stamp = broker.integer(row["time"], 1)
            # Use the exchange trade time, not merely the HTTP receive time.
            require(0 <= now() - stamp <= max_age_ms, "stale_or_future_mark")
            return {"asset": asset, "price": price, "observed_ms": stamp}
        except Exception:
            raise broker.Refused("public_mark_unverified") from None


def capture(client, marks, policy, baseline, *, account_ref, journal_path):
    """Observe account/order state around bounded public price capture; never submit."""
    risk.policy_check(policy)
    broker.digest(account_ref)
    journal_path = Path(journal_path)
    journal = balance.journal_view(journal_path)
    before_intents = journal.audit_integrity()
    stop = journal_path.resolve(strict=True).with_name(journal_path.name + ".STOP")
    require(not os.path.lexists(stop), "operator_stop")
    began = client.check_clock()
    baseline_check(baseline, account_ref, began)
    require(client.permissions() == READONLY_PERMISSIONS, "readonly_permissions_required")
    max_age = policy["max_age_ms"]

    def clock():
        now = broker.integer(client.clock(), began)
        require(now - began <= min(broker.MAX_CAPTURE_MS, max_age), "capture_budget")
        return now

    def observe():
        clock()
        account = balance.validate_account(client.account(), clock())
        require(account["account_ref"] == account_ref, "account_binding_mismatch")
        orders = broker.object_list(client._request("GET", "/api/v3/openOrders"), broker.MAX_ORDERS)
        clock()
        # Refuse any open order instead of inferring how much capital is reserved.
        require(not orders, "existing_open_orders")
        return account

    first = observe()
    assets = {row["asset"] for row in first["balances"] if row["asset"] != "USDT"}
    assets.add(policy["base"])
    require(len(assets) <= MAX_ASSETS, "mark_asset_limit")
    prices = []
    for asset in sorted(assets):
        clock()
        prices.append(marks.mark(asset, now=clock, max_age_ms=max_age))
        clock()
    second = observe()
    require(client.permissions() == READONLY_PERMISSIONS, "readonly_permissions_changed")
    finished = client.check_clock()
    require(finished >= began, "regressing_capture_clock")
    require(finished - began <= min(broker.MAX_CAPTURE_MS, max_age), "capture_budget")
    require(first == second, "account_changed_during_capture")
    require(journal.audit_integrity() == before_intents, "journal_changed_during_capture")
    require(not os.path.lexists(stop), "operator_stop")
    baseline_check(baseline, account_ref, finished)
    state = {
        "version": 1,
        "mode": "operator_supplied_spot_risk_snapshot",
        "account_ref": account_ref,
        "as_of_ms": finished,
        "utc_day": risk.utc_day(finished),
        "day_start_equity": baseline["day_start_equity"],
        "peak_equity": baseline["peak_equity"],
        "balances": second["balances"],
        "marks": prices,
        "unresolved_orders": before_intents["unresolved_count"],
        "operator_stop": False,
    }
    risk.state_check(state, policy, finished)
    return {
        "version": 1,
        "mode": "draft_live_readonly_risk_capture",
        "started_ms": began,
        "finished_ms": finished,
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
    }


def integrated_review(
    client,
    marks,
    policy,
    baseline,
    *,
    account_ref,
    journal_path,
    archive_path,
    archive_head,
    side,
    quantity,
    limit_price,
):
    # Inspect the archive before private account access, then re-read it afterwards.
    window = risk.capture_window(archive_path, archive_head, policy, clock=client.clock)
    receipt = capture(
        client, marks, policy, baseline, account_ref=account_ref, journal_path=journal_path
    )
    current = risk.capture_window(archive_path, archive_head, policy, clock=client.clock)
    require(current == window, "archive_changed_during_account_capture")
    result = risk.review(
        current,
        policy,
        receipt["state"],
        side=side,
        quantity=quantity,
        limit_price=limit_price,
        now=client.clock(),
    )
    receipt["review"] = result
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    identity = sub.add_parser("identify")
    identity.add_argument("--allow-live-readonly", action="store_true", required=True)
    collect = sub.add_parser("capture")
    collect.add_argument("--allow-live-readonly", action="store_true", required=True)
    for name in ("policy", "baseline", "journal", "output"):
        collect.add_argument("--" + name, type=Path, required=True)
    for name in ("policy-sha256", "baseline-sha256", "account-ref"):
        collect.add_argument("--" + name, required=True)
    collect.add_argument("--archive", type=Path)
    for name in ("archive-head", "side", "quantity", "limit-price"):
        collect.add_argument("--" + name)
    args = parser.parse_args(argv)
    try:
        if args.command == "identify":
            client = ReadOnlyClient(
                os.environ.get("BINANCE_LIVE_READONLY_API_KEY"),
                os.environ.get("BINANCE_LIVE_READONLY_API_SECRET"),
            )
            client.check_clock()
            require(client.permissions() == READONLY_PERMISSIONS, "readonly_permissions_required")
            account = balance.validate_account(client.account(), client.clock())
            print(
                broker.canonical(
                    {
                        "mode": "live_readonly_identity",
                        "account_ref": account["account_ref"],
                        "readonly_key_permissions_checked": True,
                        "safe_to_submit": False,
                    }
                ).decode("ascii")
            )
            return 0
        review_args = (args.archive, args.archive_head, args.side, args.quantity, args.limit_price)
        require(
            all(value is None for value in review_args)
            or all(value is not None for value in review_args),
            "incomplete_integrated_review",
        )
        target = broker.preflight_destination(args.output)
        journal = args.journal.resolve(strict=True)
        reserved = {
            Path(str(journal) + suffix) for suffix in ("", "-wal", "-shm", "-journal", ".STOP")
        }
        require(target not in reserved, "output_path_conflict")
        policy = risk.policy_check(risk.read_pinned(args.policy, args.policy_sha256))
        baseline = risk.read_pinned(args.baseline, args.baseline_sha256)
        baseline_check(baseline, args.account_ref, broker.now_ms())
        client = ReadOnlyClient(
            os.environ.get("BINANCE_LIVE_READONLY_API_KEY"),
            os.environ.get("BINANCE_LIVE_READONLY_API_SECRET"),
        )
        if args.archive is None:
            receipt = capture(
                client,
                PublicMarks(),
                policy,
                baseline,
                account_ref=args.account_ref,
                journal_path=args.journal,
            )
        else:
            receipt = integrated_review(
                client,
                PublicMarks(),
                policy,
                baseline,
                account_ref=args.account_ref,
                journal_path=args.journal,
                archive_path=args.archive,
                archive_head=args.archive_head,
                side=args.side,
                quantity=args.quantity,
                limit_price=args.limit_price,
            )
        receipt["policy_sha256"] = args.policy_sha256
        receipt["baseline_sha256"] = args.baseline_sha256
        digest = broker.publish(target, receipt)
        print(
            broker.canonical(
                {
                    "capture_sha256": digest,
                    "asset_count": len(receipt["state"]["marks"]),
                    "decision": receipt.get("review", {}).get("decision"),
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        return 3 if receipt.get("review", {}).get("decision") == "blocked" else 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Read-only risk capture refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
