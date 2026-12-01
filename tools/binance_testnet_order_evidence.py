"""Capture specific terminal Spot Testnet orders, never submit or cancel orders."""

import argparse
import os
import re
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_testnet_readonly as broker

MODE = "testnet_terminal_order_observation"
MAX_LOOKUPS = 4
TERMINAL = ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED")
ID = re.compile(r"(0|[1-9][0-9]{0,18})\Z")


def require(condition, reason):
    broker.require(condition, reason)


def parse_order(value):
    parts = value.split(":")
    require(len(parts) == 2 and ID.fullmatch(parts[1]), "invalid_order_lookup")
    return {"symbol": broker.symbol(parts[0]), "order_id": broker.integer(int(parts[1]))}


def scope(lookups):
    require(isinstance(lookups, list) and 1 <= len(lookups) <= MAX_LOOKUPS, "invalid_lookup_count")
    rows = []
    for item in lookups:
        require(
            isinstance(item, dict) and set(item) == {"symbol", "order_id"}, "invalid_order_lookup"
        )
        rows.append(
            {"symbol": broker.symbol(item["symbol"]), "order_id": broker.integer(item["order_id"])}
        )
    keys = [(row["symbol"], row["order_id"]) for row in rows]
    require(len(keys) == len(set(keys)), "duplicate_order_lookup")
    return sorted(rows, key=lambda row: (row["symbol"], row["order_id"]))


def normalize_order(raw, lookup, observed_ms):
    require(isinstance(raw, dict), "invalid_terminal_order")
    require(
        raw["symbol"] == lookup["symbol"]
        and broker.integer(raw["orderId"]) == lookup["order_id"],
        "order_identity_mismatch",
    )
    status = broker.enum(raw["status"], TERMINAL)
    original = broker.amount(raw["origQty"], positive=True)
    filled = broker.amount(raw["executedQty"])
    quote = broker.amount(raw["cummulativeQuoteQty"])
    require(broker.amount(raw["origQuoteOrderQty"]) == "0", "quote_order_qty_unsupported")
    require(Decimal(filled) <= Decimal(original), "invalid_terminal_quantity")
    require((filled == "0") == (quote == "0"), "inconsistent_terminal_quote")
    if status == "FILLED":
        require(filled == original, "incomplete_filled_order")
    else:
        require(Decimal(filled) < Decimal(original), "invalid_terminal_status")
    if status == "REJECTED":
        require(filled == "0", "rejected_order_has_fills")
    created = broker.timestamp(raw["time"], observed_ms)
    updated = broker.timestamp(raw["updateTime"], observed_ms)
    require(created <= updated, "regressing_order_time")
    return {
        **lookup,
        "status": status,
        "side": broker.enum(raw["side"], ("BUY", "SELL")),
        "type": broker.enum(raw["type"], broker.ORDER_TYPES),
        "price": broker.amount(raw["price"]),
        "original_qty": original,
        "filled_qty": filled,
        "cumulative_quote_qty": quote,
        "stop_price": broker.amount(raw["stopPrice"]),
        "iceberg_qty": broker.amount(raw["icebergQty"]),
        "created_ms": created,
        "updated_ms": updated,
    }


def validate(data):
    require(isinstance(data, dict), "invalid_terminal_evidence")
    fields = {
        "version",
        "mode",
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
        "account_ref",
        "account_update_ms",
        "started_ms",
        "finished_ms",
        "lookups",
        "orders",
    }
    require(set(data) == fields, "invalid_terminal_evidence_schema")
    require(type(data["version"]) is int and data["version"] == 1, "invalid_version")
    require(data["mode"] == MODE, "wrong_evidence_mode")
    for field in (
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
    ):
        require(data[field] is False, "invalid_evidence_flag")
    broker.digest(data["account_ref"])
    began = broker.integer(data["started_ms"], 1)
    end = broker.integer(data["finished_ms"], began, began + broker.MAX_CAPTURE_MS)
    broker.timestamp(data["account_update_ms"], end, allow_zero=True)
    lookups = scope(data["lookups"])
    require(lookups == data["lookups"], "noncanonical_lookup_scope")
    orders = broker.object_list(data["orders"], MAX_LOOKUPS)
    require(len(orders) == len(lookups), "incomplete_terminal_evidence")
    for row, lookup in zip(orders, lookups):
        normalized = normalize_order(
            {
                "symbol": row["symbol"],
                "orderId": row["order_id"],
                "status": row["status"],
                "side": row["side"],
                "type": row["type"],
                "price": row["price"],
                "origQty": row["original_qty"],
                "executedQty": row["filled_qty"],
                "cummulativeQuoteQty": row["cumulative_quote_qty"],
                "origQuoteOrderQty": "0",
                "stopPrice": row["stop_price"],
                "icebergQty": row["iceberg_qty"],
                "time": row["created_ms"],
                "updateTime": row["updated_ms"],
            },
            lookup,
            end,
        )
        require(normalized == row, "noncanonical_terminal_order")
    return data


def capture(reader, lookups):
    lookups = scope(lookups)
    began = reader.check_clock()

    def check_budget():
        now = broker.integer(reader.clock(), began)
        require(now - began <= broker.MAX_CAPTURE_MS, "capture_time_budget")
        return now

    def observe():
        check_budget()
        raw = reader.get("account")
        account = broker.normalize_account(raw, reader.secret, check_budget())
        rows = []
        for lookup in lookups:
            check_budget()
            response = reader.query_order(lookup["symbol"], lookup["order_id"])
            rows.append(normalize_order(response, lookup, check_budget()))
        return account, rows

    first = observe()
    second = observe()
    check_budget()
    finished = reader.check_clock()
    require(0 <= finished - began <= broker.MAX_CAPTURE_MS, "capture_time_budget")
    require(first == second, "terminal_observations_changed")
    account, orders = second
    return validate(
        {
            "version": 1,
            "mode": MODE,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "key_permissions_verified": False,
            "history_complete": False,
            "atomic_broker_snapshot": False,
            "account_ref": account["account_ref"],
            "account_update_ms": account["account_update_ms"],
            "started_ms": began,
            "finished_ms": finished,
            "lookups": lookups,
            "orders": orders,
        }
    )


def read_evidence(path, expected_sha256):
    raw = broker.read_evidence_bytes(path, broker.digest(expected_sha256))
    result = validate(broker.decode(raw))
    require(broker.canonical(result) == raw, "noncanonical_terminal_evidence")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-testnet-readonly", action="store_true", required=True)
    parser.add_argument("--order", action="append", required=True, help="SYMBOL:orderId")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        destination = broker.preflight_destination(args.output)
        lookups = scope([parse_order(item) for item in args.order])
        reader = broker.TestnetReader(
            os.environ.get("BINANCE_TESTNET_API_KEY"),
            os.environ.get("BINANCE_TESTNET_API_SECRET"),
        )
        data = capture(reader, lookups)
        print(
            broker.canonical(
                {
                    "mode": MODE,
                    "live_orders_enabled": False,
                    "safe_to_submit": False,
                    "history_complete": False,
                    "order_count": len(data["orders"]),
                    "evidence_sha256": broker.publish(destination, data),
                }
            ).decode("ascii")
        )
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Terminal Testnet evidence refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
