"""One manually authorized Spot Testnet IOC order, never a real-money order.

Requires a dedicated existing journal, account binding and explicit order terms.
No production host, strategy scheduler, automatic retries or ledger reconciliation.
"""

import argparse
import hashlib
import hmac
import os
import re
import stat
import sys
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "packages/core"))

from trading_core.order_intent_journal import OrderIntentJournal

from tools import binance_testnet_readonly as broker

BASE = re.compile(r"[A-Z0-9]{2,20}\Z")
CLIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,35}\Z")
HOST = "https://testnet.binance.vision"


def require(condition, reason):
    broker.require(condition, reason)


def order_terms(base, side, quantity, price, max_notional, client_id):
    require(isinstance(base, str) and BASE.fullmatch(base) and base != "USDT", "invalid_base")
    require(side in ("BUY", "SELL"), "invalid_side")
    require(isinstance(client_id, str) and CLIENT.fullmatch(client_id), "invalid_client_id")
    quantity = broker.amount(quantity, positive=True)
    price = broker.amount(price, positive=True)
    cap = broker.amount(max_notional, positive=True)
    require(Fraction(quantity) * Fraction(price) <= Fraction(cap), "notional_limit")
    return {
        "base": base,
        "quote": "USDT",
        "symbol": base + "USDT",
        "side": side,
        "quantity": quantity,
        "price": price,
        "max_notional": cap,
        "client_id": client_id,
    }


def normalize_terms(terms):
    require(isinstance(terms, dict), "invalid_terms")
    expected = order_terms(
        terms["base"],
        terms["side"],
        terms["quantity"],
        terms["price"],
        terms["max_notional"],
        terms["client_id"],
    )
    require(expected == terms, "noncanonical_terms")
    return expected


class TestnetSender:
    """Separate POST transport; the existing read-only reader remains GET-only."""

    def __init__(self, reader):
        self.reader = reader

    def _post(self, route, terms):
        require(route in ("order/test", "order"), "unsupported_submit_route")
        terms = normalize_terms(terms)
        params = {
            "symbol": terms["symbol"],
            "side": terms["side"],
            "type": "LIMIT",
            "timeInForce": "IOC",
            "quantity": terms["quantity"],
            "price": terms["price"],
            "newClientOrderId": terms["client_id"],
            "newOrderRespType": "ACK",
            "recvWindow": 5000,
            "timestamp": broker.integer(self.reader.clock(), 1),
        }
        query = urlencode(params)
        signature = hmac.new(
            self.reader.secret.encode("ascii"), query.encode("ascii"), hashlib.sha256
        ).hexdigest()
        request = Request(
            f"{HOST}/api/v3/{route}",
            data=(query + "&signature=" + signature).encode("ascii"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "X-MBX-APIKEY": self.reader.key,
            },
        )
        try:
            with self.reader.opener.open(request, timeout=10) as response:
                require(response.status == 200, "testnet_post_refused")
                raw = response.read(broker.MAX_RESPONSE + 1)
            require(len(raw) <= broker.MAX_RESPONSE, "oversized_testnet_response")
            result = broker.decode(raw)
            require(isinstance(result, dict) and "code" not in result, "testnet_api_refused")
            return result
        except Exception:
            # No raw response, signed URL, credential or automatic retry.
            raise broker.Refused("testnet_post_result_unverified") from None

    def validate_order(self, terms):
        require(self._post("order/test", terms) == {}, "unexpected_test_order_response")

    def submit_once(self, terms):
        raw = self._post("order", terms)
        require(
            raw["symbol"] == terms["symbol"] and raw["clientOrderId"] == terms["client_id"],
            "ack_identity_mismatch",
        )
        return {
            "symbol": terms["symbol"],
            "client_id": terms["client_id"],
            "order_id": broker.integer(raw["orderId"]),
            "transaction_ms": broker.timestamp(raw["transactTime"], self.reader.clock()),
        }


def submit(
    reader,
    terms,
    *,
    journal_path,
    expected_account_ref,
    plan_output,
    ack_output,
    allow_testnet_order=False,
):
    """Persist an unresolved intent BEFORE the only matching-engine POST."""
    require(allow_testnet_order is True, "explicit_testnet_opt_in_required")
    terms = normalize_terms(terms)
    broker.digest(expected_account_ref)
    journal_path = Path(journal_path)
    info = journal_path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_journal_file")
    journal_path = journal_path.resolve(strict=True)
    stop = journal_path.with_name(journal_path.name + ".STOP")
    plan_path = broker.preflight_destination(plan_output)
    ack_path = broker.preflight_destination(ack_output)
    require(
        plan_path != ack_path
        and stop not in (plan_path, ack_path)
        and all(
            path not in (plan_path, ack_path)
            for path in (
                journal_path,
                Path(str(journal_path) + "-wal"),
                Path(str(journal_path) + "-shm"),
                Path(str(journal_path) + "-journal"),
            )
        ),
        "output_path_conflict",
    )
    require(not os.path.lexists(stop), "operator_stop")
    view = OrderIntentJournal.open_existing_readonly(journal_path)
    require(view.audit_integrity()["unresolved_count"] == 0, "unresolved_intent")
    require(view.get(terms["client_id"]) is None, "duplicate_client_intent")
    reader.check_clock()
    account = broker.normalize_account(reader.get("account"), reader.secret, reader.clock())
    require(account["account_ref"] == expected_account_ref, "account_binding_mismatch")
    require(account["account_flags"]["canTrade"] is True, "account_trading_disabled")
    require(reader.get("openOrders", all_symbols=True) == [], "existing_open_orders")
    balances = {row["asset"]: Fraction(row["free"]) for row in account["balances"]}
    quantity = Fraction(terms["quantity"])
    price = Fraction(terms["price"])
    if terms["side"] == "BUY":
        require(balances.get("USDT", 0) >= quantity * price, "insufficient_free_quote")
    else:
        require(balances.get(terms["base"], 0) >= quantity, "insufficient_free_base")
    sender = TestnetSender(reader)
    require(not os.path.lexists(stop), "operator_stop")
    sender.validate_order(terms)
    reader.check_clock()
    require(not os.path.lexists(stop), "operator_stop")
    plan = {
        "version": 1,
        "mode": "manual_spot_testnet_ioc_intent",
        "live_orders_enabled": False,
        "real_money": False,
        "account_ref": expected_account_ref,
        "terms": terms,
        "test_order_validation_passed": True,
        "gross_cap_excludes_fees": True,
        "full_ledger_reconciled": False,
    }
    plan_sha = broker.publish(plan_path, plan)
    journal = OrderIntentJournal(journal_path)
    journal.reserve(
        terms["client_id"],
        terms["base"] + "/USDT",
        terms["side"].lower(),
        terms["quantity"],
        new_only=True,
    )
    # A crash before, during or after POST never authorizes a retry.
    journal.mark_uncertain(terms["client_id"])
    require(not os.path.lexists(stop), "operator_stop")
    acknowledgment = sender.submit_once(terms)
    receipt = {
        "version": 1,
        "mode": "manual_spot_testnet_order_ack",
        "live_orders_enabled": False,
        "real_money": False,
        "matching_engine_acknowledged": True,
        "fill_verified": False,
        "full_ledger_reconciled": False,
        "safe_to_retry": False,
        "account_ref": expected_account_ref,
        "plan_sha256": plan_sha,
        "ack": acknowledgment,
    }
    broker.publish(ack_path, receipt)
    # Even an ACK must remain uncertain until independent broker reconciliation.
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-testnet-order", action="store_true", required=True)
    for name in ("base", "side", "quantity", "price", "max-notional", "client-id"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--expected-account-ref", required=True)
    for name in ("journal", "plan-output", "ack-output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        terms = order_terms(
            args.base, args.side, args.quantity, args.price, args.max_notional, args.client_id
        )
        reader = broker.TestnetReader(
            os.environ.get("BINANCE_TESTNET_API_KEY"),
            os.environ.get("BINANCE_TESTNET_API_SECRET"),
        )
        receipt = submit(
            reader,
            terms,
            journal_path=args.journal,
            expected_account_ref=args.expected_account_ref,
            plan_output=args.plan_output,
            ack_output=args.ack_output,
            allow_testnet_order=args.allow_testnet_order,
        )
        print(broker.canonical(receipt).decode("ascii"))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print(
            "Testnet order outcome not established; inspect journal and broker. Do not retry.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
