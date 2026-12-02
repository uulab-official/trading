"""Draft operator-supervised Binance production spot adapter.

NOT a released automated trading service. No automatic strategy or order retry.
All real-money order terms must be selected and approved by the local operator.
"""

import argparse
import hashlib
import hmac
import os
import stat
import sys
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker
from tools import binance_testnet_submit as order

HOST = "https://api.binance.com"
MAX_PLAN_AGE_MS = 300_000
PERMISSIONS = {
    "enableReading": True,
    "ipRestrict": True,
    "enableSpotAndMarginTrading": True,
    "enableWithdrawals": False,
    "enableInternalTransfer": False,
    "permitsUniversalTransfer": False,
    "enableMargin": False,
    "enableFutures": False,
    "enableVanillaOptions": False,
    "enablePortfolioMarginTrading": False,
    "enableFixApiTrade": False,
    "enableFixReadOnly": False,
}
ROUTES = frozenset(
    {
        ("GET", "/api/v3/time"),
        ("GET", "/api/v3/account"),
        ("GET", "/api/v3/openOrders"),
        ("GET", "/api/v3/order"),
        ("GET", "/api/v3/myTrades"),
        ("GET", "/sapi/v1/account/apiRestrictions"),
        ("POST", "/api/v3/order/test"),
        ("POST", "/api/v3/order"),
    }
)


def require(condition, reason):
    broker.require(condition, reason)


class LiveSpotClient:
    """Fixed production host; dedicated HMAC credentials, no redirects or retries."""

    def __init__(self, key, secret, *, opener=None, clock=broker.now_ms):
        require(isinstance(key, str) and broker.KEY.fullmatch(key), "invalid_live_key")
        require(isinstance(secret, str) and broker.KEY.fullmatch(secret), "invalid_live_secret")
        self.key = key
        self.secret = secret
        self.clock = clock
        self.opener = opener or build_opener(ProxyHandler({}), broker.NoRedirect())

    def _request(self, method, route, params=None):
        require((method, route) in ROUTES, "unsupported_live_route")
        params = dict(params or {})
        headers = {"Accept": "application/json"}
        if route == "/api/v3/time":
            require(not params, "unexpected_clock_parameters")
            query = ""
        else:
            require(not {"timestamp", "recvWindow", "signature"} & params.keys(), "reserved_params")
            params.update(timestamp=broker.integer(self.clock(), 1), recvWindow=5000)
            query = urlencode(params)
            signature = hmac.new(
                self.secret.encode("ascii"), query.encode("ascii"), hashlib.sha256
            ).hexdigest()
            query += "&signature=" + signature
            headers["X-MBX-APIKEY"] = self.key
        url = HOST + route
        body = None
        if method == "GET":
            if query:
                url += "?" + query
        else:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = query.encode("ascii")
        try:
            request = Request(url, data=body, method=method, headers=headers)
            with self.opener.open(request, timeout=10) as response:
                require(response.status == 200, "live_http_refused")
                raw = response.read(broker.MAX_RESPONSE + 1)
            require(0 < len(raw) <= broker.MAX_RESPONSE, "invalid_live_response_size")
            value = broker.decode(raw)
            require(not (isinstance(value, dict) and "code" in value), "live_api_refused")
            return value
        except Exception:
            raise broker.Refused("live_request_outcome_unverified") from None

    def check_clock(self):
        before = broker.integer(self.clock(), 1)
        raw = self._request("GET", "/api/v3/time")
        after = broker.integer(self.clock(), before)
        server = broker.integer(raw["serverTime"], 1)
        require(after - before <= 5000, "clock_latency")
        require(
            before - broker.MAX_CLOCK_SKEW_MS <= server <= after + broker.MAX_CLOCK_SKEW_MS,
            "clock_skew",
        )
        return after

    def _account_with_uid(self):
        """Keep the raw exchange identity in memory for local cross-key review only."""
        raw = self._request("GET", "/api/v3/account")
        account = broker.normalize_account(raw, self.secret, self.clock())
        uid = broker.integer(raw["uid"], 1)
        # Domain separation: a Testnet account reference cannot approve a live order.
        account["account_ref"] = hmac.new(
            self.secret.encode("ascii"),
            f"live-spot-account-v1:{uid}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        return uid, account

    def account(self):
        return self._account_with_uid()[1]

    def permissions(self):
        raw = self._request("GET", "/sapi/v1/account/apiRestrictions")
        require(isinstance(raw, dict), "invalid_key_permissions")
        require(set(PERMISSIONS).issubset(raw), "missing_key_permissions")
        require(
            set(raw).issubset(set(PERMISSIONS) | {"createTime", "tradingAuthorityExpirationTime"}),
            "unknown_key_permission_field",
        )
        for name in ("createTime", "tradingAuthorityExpirationTime"):
            if name in raw:
                broker.integer(raw[name])
        return {name: broker.boolean(raw[name]) for name in PERMISSIONS}

    def preflight(self, terms, expected_account_ref):
        terms = order.normalize_terms(terms)
        broker.digest(expected_account_ref)
        self.check_clock()
        require(self.permissions() == PERMISSIONS, "unsafe_or_unverified_key_permissions")
        account = self.account()
        require(account["account_ref"] == expected_account_ref, "account_binding_mismatch")
        require(account["account_flags"]["canTrade"], "account_trading_disabled")
        require(self._request("GET", "/api/v3/openOrders") == [], "existing_open_orders")
        balances = {row["asset"]: Fraction(row["free"]) for row in account["balances"]}
        quantity, price = Fraction(terms["quantity"]), Fraction(terms["price"])
        if terms["side"] == "BUY":
            # Strict headroom, not an assertion about actual commission.
            require(balances.get("USDT", 0) > quantity * price, "insufficient_quote_headroom")
        else:
            require(balances.get(terms["base"], 0) >= quantity, "insufficient_free_base")
        return self.check_clock()

    @staticmethod
    def _order_params(terms):
        terms = order.normalize_terms(terms)
        return {
            "symbol": terms["symbol"],
            "side": terms["side"],
            "type": "LIMIT",
            "timeInForce": "IOC",
            "quantity": terms["quantity"],
            "price": terms["price"],
            "newClientOrderId": terms["client_id"],
            "newOrderRespType": "ACK",
        }

    def validate_order(self, terms):
        result = self._request("POST", "/api/v3/order/test", self._order_params(terms))
        require(result == {}, "unexpected_test_order_response")

    def _submit_once(self, terms):
        raw = self._request("POST", "/api/v3/order", self._order_params(terms))
        require(
            raw["symbol"] == terms["symbol"] and raw["clientOrderId"] == terms["client_id"],
            "ack_identity_mismatch",
        )
        return {
            "symbol": terms["symbol"],
            "client_id": terms["client_id"],
            "order_id": broker.integer(raw["orderId"]),
            "transaction_ms": broker.timestamp(raw["transactTime"], self.clock()),
        }

    def query_order(self, terms):
        terms = order.normalize_terms(terms)
        raw = self._request(
            "GET",
            "/api/v3/order",
            {"symbol": terms["symbol"], "origClientOrderId": terms["client_id"]},
        )
        require(
            raw["symbol"] == terms["symbol"] and raw["clientOrderId"] == terms["client_id"],
            "order_identity_mismatch",
        )
        require(
            raw["side"] == terms["side"]
            and raw["type"] == "LIMIT"
            and raw["timeInForce"] == "IOC"
            and broker.amount(raw["origQty"]) == terms["quantity"]
            and broker.amount(raw["price"]) == terms["price"],
            "order_terms_mismatch",
        )
        filled = broker.amount(raw["executedQty"])
        quote = broker.amount(raw["cummulativeQuoteQty"])
        require(Fraction(filled) <= Fraction(terms["quantity"]), "overfill")
        require((filled == "0") == (quote == "0"), "inconsistent_quote")
        status = broker.enum(
            raw["status"],
            (
                *broker.OPEN_STATUSES,
                "FILLED",
                "CANCELED",
                "EXPIRED",
                "EXPIRED_IN_MATCH",
                "REJECTED",
            ),
        )
        if status == "FILLED":
            require(filled == terms["quantity"], "incomplete_filled_order")
        else:
            require(Fraction(filled) < Fraction(terms["quantity"]), "invalid_order_status")
        if status in ("NEW", "REJECTED"):
            require(filled == "0", "unexpected_fills_for_status")
        if status == "PARTIALLY_FILLED":
            require(filled != "0", "missing_partial_fill")
        observed = broker.integer(self.clock(), 1)
        created = broker.timestamp(raw["time"], observed)
        updated = broker.timestamp(raw["updateTime"], observed)
        require(created <= updated, "regressing_order_timestamp")
        return {
            "symbol": terms["symbol"],
            "client_id": terms["client_id"],
            "order_id": broker.integer(raw["orderId"]),
            "created_ms": created,
            "updated_ms": updated,
            "status": status,
            "filled_qty": filled,
            "cumulative_quote_qty": quote,
            "full_ledger_reconciled": False,
            "safe_to_retry": False,
        }

    def order_trades(self, terms, order_id):
        """One bounded, order-scoped signed GET; never submit or retry."""
        terms = order.normalize_terms(terms)
        order_id = broker.integer(order_id)
        raw = self._request(
            "GET",
            "/api/v3/myTrades",
            {"symbol": terms["symbol"], "orderId": order_id, "limit": 1000},
        )
        rows = broker.normalize_trades(raw, terms["symbol"], self.clock(), 1000)
        require(len(rows) < 1000, "trade_page_may_be_truncated")
        require(all(row["order_id"] == order_id for row in rows), "trade_order_mismatch")
        return rows


class ReadOnlyEvidenceClient(LiveSpotClient):
    """GET-only account and execution observations, even with a trading-enabled key.

    Preserves the original key-derived account reference for retained plans.
    This is a transport restriction, not a replacement for key permissions.
    """

    def _request(self, method, route, params=None):
        require(method == "GET", "readonly_evidence_route_refused")
        return super()._request(method, route, params)


def prepare(client, terms, account_ref, output):
    destination = broker.preflight_destination(output)
    terms = order.normalize_terms(terms)
    client.preflight(terms, account_ref)
    client.validate_order(terms)
    now = client.check_clock()
    plan = {
        "version": 1,
        "mode": "draft_live_spot_ioc_plan",
        "account_ref": account_ref,
        "terms": terms,
        "created_ms": now,
        "expires_ms": now + MAX_PLAN_AGE_MS,
        "test_validation_passed": True,
        "matching_order_sent": False,
        "gross_cap_excludes_fees": True,
        "automatic_execution_approved": False,
    }
    return plan, broker.publish(destination, plan)


def read_plan(path, digest):
    raw = broker.read_evidence_bytes(path, broker.digest(digest))
    plan = broker.decode(raw)
    require(broker.canonical(plan) == raw, "noncanonical_plan")
    require(
        isinstance(plan, dict)
        and set(plan)
        == {
            "version",
            "mode",
            "account_ref",
            "terms",
            "created_ms",
            "expires_ms",
            "test_validation_passed",
            "matching_order_sent",
            "gross_cap_excludes_fees",
            "automatic_execution_approved",
        },
        "invalid_live_plan_schema",
    )
    require(
        type(plan["version"]) is int
        and plan["version"] == 1
        and plan["mode"] == "draft_live_spot_ioc_plan"
        and plan["test_validation_passed"] is True
        and plan["matching_order_sent"] is False
        and plan["gross_cap_excludes_fees"] is True
        and plan["automatic_execution_approved"] is False,
        "invalid_live_plan",
    )
    broker.digest(plan["account_ref"])
    order.normalize_terms(plan["terms"])
    start = broker.integer(plan["created_ms"], 1)
    require(broker.integer(plan["expires_ms"], start) - start == MAX_PLAN_AGE_MS, "bad_plan_expiry")
    return plan


def attempt_guard_path(state_dir, account_ref):
    """One durable attempt slot per key-derived account in a private local directory."""
    path = Path(state_dir)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode), "unsafe_live_state_directory")
    require(info.st_uid == os.getuid(), "live_state_directory_owner")
    require(stat.S_IMODE(info.st_mode) == 0o700, "live_state_directory_not_private")
    path = path.resolve(strict=True)
    return path / (broker.digest(account_ref) + ".attempt.json")


def execute_once(
    client, *, plan_path, plan_sha256, journal_path, state_dir, ack_output, confirm
):
    """Draft, operator-approved single attempt. Never invoke from an automatic worker."""
    plan = read_plan(plan_path, plan_sha256)
    terms = plan["terms"]
    guard = attempt_guard_path(state_dir, plan["account_ref"])
    require(not os.path.lexists(guard), "account_attempt_already_recorded")
    journal_path = Path(journal_path)
    info = journal_path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_journal")
    journal_path = journal_path.resolve(strict=True)
    stop = journal_path.with_name(journal_path.name + ".STOP")
    ack = broker.preflight_destination(ack_output)
    require(
        ack
        not in (
            stop,
            guard,
            journal_path,
            Path(str(journal_path) + "-wal"),
            Path(str(journal_path) + "-shm"),
            Path(str(journal_path) + "-journal"),
        ),
        "ack_path_conflict",
    )
    require(guard != journal_path, "guard_path_conflict")
    require(not os.path.lexists(stop), "operator_stop")
    journal = order.OrderIntentJournal.open_existing_readonly(journal_path)
    require(journal.audit_integrity()["intent_count"] == 0, "dedicated_unused_journal_required")
    require(plan["created_ms"] <= client.clock() <= plan["expires_ms"], "expired_live_plan")
    # Confirmation must describe the exact order and digest, not a generic yes.
    require(confirm(plan, plan_sha256) is True, "operator_approval_missing")
    client.preflight(terms, plan["account_ref"])
    client.validate_order(terms)
    now = client.check_clock()
    require(plan["created_ms"] <= now <= plan["expires_ms"], "expired_live_plan")
    require(read_plan(plan_path, plan_sha256) == plan, "live_plan_changed")
    require(not os.path.lexists(stop), "operator_stop")
    # Exclusive, fsynced publication before the journal and before any matching
    # POST. The guard is deliberately never cleared by this draft. Even a failure
    # writing the journal or an ACK requires independent operator review.
    require(
        attempt_guard_path(state_dir, plan["account_ref"]) == guard,
        "live_state_directory_changed",
    )
    broker.publish(
        guard,
        {
            "version": 1,
            "mode": "draft_live_account_attempt_guard",
            "account_ref": plan["account_ref"],
            "plan_sha256": plan_sha256,
            "client_id": terms["client_id"],
            "reserved_ms": now,
            "matching_order_outcome_known": False,
            "safe_to_retry": False,
        },
    )
    journal = order.OrderIntentJournal(journal_path)
    journal.reserve(
        terms["client_id"],
        terms["base"] + "/USDT",
        terms["side"].lower(),
        terms["quantity"],
        new_only=True,
    )
    journal.mark_uncertain(terms["client_id"])
    require(not os.path.lexists(stop), "operator_stop")
    require(plan["created_ms"] <= client.clock() <= plan["expires_ms"], "expired_live_plan")
    result = client._submit_once(terms)
    receipt = {
        "version": 1,
        "mode": "draft_live_spot_ioc_ack",
        "real_money_order_acknowledged": True,
        "account_ref": plan["account_ref"],
        "plan_sha256": plan_sha256,
        "ack": result,
        "fill_verified": False,
        "full_ledger_reconciled": False,
        "safe_to_retry": False,
    }
    broker.publish(ack, receipt)
    return receipt


def terminal_confirm(plan, digest):
    require(sys.stdin.isatty() and sys.stderr.isatty(), "interactive_terminal_required")
    terms = plan["terms"]
    print("REAL MONEY / ONE ORDER / NO AUTOMATIC RETRY", file=sys.stderr)
    print(broker.canonical(terms).decode("ascii"), file=sys.stderr)
    print(f"Plan SHA-256: {digest}", file=sys.stderr)
    print("Type the complete plan SHA-256 to authorize this exact order:", file=sys.stderr)
    return sys.stdin.readline().strip() == digest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    account = sub.add_parser("account")
    account.add_argument("--allow-live-readonly", action="store_true", required=True)
    preview = sub.add_parser("prepare")
    preview.add_argument("--allow-live-validation", action="store_true", required=True)
    for field in ("base", "side", "quantity", "price", "max-notional", "client-id", "account-ref"):
        preview.add_argument("--" + field, required=True)
    preview.add_argument("--output", type=Path, required=True)
    submit = sub.add_parser("submit")
    submit.add_argument("--allow-real-money-order", action="store_true", required=True)
    submit.add_argument("--plan", type=Path, required=True)
    submit.add_argument("--plan-sha256", required=True)
    submit.add_argument("--journal", type=Path, required=True)
    submit.add_argument("--state-dir", type=Path, required=True)
    submit.add_argument("--ack-output", type=Path, required=True)
    query = sub.add_parser("query")
    query.add_argument("--allow-live-readonly", action="store_true", required=True)
    query.add_argument("--plan", type=Path, required=True)
    query.add_argument("--plan-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        client_type = (
            ReadOnlyEvidenceClient if args.command in ("account", "query") else LiveSpotClient
        )
        client = client_type(
            os.environ.get("BINANCE_LIVE_API_KEY"), os.environ.get("BINANCE_LIVE_API_SECRET")
        )
        if args.command == "account":
            client.check_clock()
            result = client.account()
            print(
                broker.canonical(
                    {
                        "mode": "live_readonly",
                        "account_ref": result["account_ref"],
                        "account_flags": result["account_flags"],
                        "balance_count": len(result["balances"]),
                        "permissions": client.permissions(),
                        "matching_order_sent": False,
                    }
                ).decode("ascii")
            )
        elif args.command == "prepare":
            terms = order.order_terms(
                args.base, args.side, args.quantity, args.price, args.max_notional, args.client_id
            )
            plan, digest = prepare(client, terms, args.account_ref, args.output)
            print(broker.canonical({"plan_sha256": digest, "plan": plan}).decode("ascii"))
        elif args.command == "query":
            plan = read_plan(args.plan, args.plan_sha256)
            client.check_clock()
            require(
                client.account()["account_ref"] == plan["account_ref"], "account_binding_mismatch"
            )
            print(broker.canonical(client.query_order(plan["terms"])).decode("ascii"))
        else:
            receipt = execute_once(
                client,
                plan_path=args.plan,
                plan_sha256=args.plan_sha256,
                journal_path=args.journal,
                state_dir=args.state_dir,
                ack_output=args.ack_output,
                confirm=terminal_confirm,
            )
            print(broker.canonical(receipt).decode("ascii"))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print(
            "Live outcome not established; inspect journal and broker. Do not retry.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
