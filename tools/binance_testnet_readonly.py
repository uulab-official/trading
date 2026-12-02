"""Explicit Binance SPOT TESTNET read-only observations and offline comparison.

No production host, order mutation, token issuance, automatic retry, or trading
worker. Never import these observations into the simulated economic ledger.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

HOST = "https://testnet.binance.vision"
MODE = "binance_spot_testnet_readonly"
ROUTES = ("time", "account", "openOrders", "myTrades")
MAX_RESPONSE = 4 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024
MAX_BALANCES = 4096
MAX_ORDERS = 2048
MAX_TRADES = 100
MAX_WINDOW_TRADES = 1000
MAX_WINDOW_MS = 86_400_000
MAX_CLOCK_SKEW_MS = 1000
MAX_CAPTURE_MS = 60_000
ASSET = re.compile(r"[A-Z0-9]{1,32}\Z")
SYMBOL = re.compile(r"[A-Z0-9]{2,32}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")
AMOUNT = re.compile(r"[0-9]{1,32}(?:\.[0-9]{1,18})?\Z")
KEY = re.compile(r"[A-Za-z0-9]{16,256}\Z")
OPEN_STATUSES = ("NEW", "PARTIALLY_FILLED", "PENDING_NEW", "PENDING_CANCEL")
ORDER_TYPES = (
    "LIMIT",
    "MARKET",
    "STOP_LOSS",
    "STOP_LOSS_LIMIT",
    "TAKE_PROFIT",
    "TAKE_PROFIT_LIMIT",
    "LIMIT_MAKER",
)


class Refused(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def unique_object(pairs):
    output = {}
    for name, value in pairs:
        require(name not in output, "duplicate_json_key")
        output[name] = value
    return output


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object)


def now_ms():
    return time.time_ns() // 1_000_000


def integer(value, minimum=0, maximum=(1 << 63) - 1):
    require(type(value) is int and minimum <= value <= maximum, "invalid_integer")
    return value


def boolean(value):
    require(type(value) is bool, "invalid_boolean")
    return value


def asset(value):
    require(isinstance(value, str) and ASSET.fullmatch(value), "invalid_asset")
    return value


def symbol(value):
    require(isinstance(value, str) and SYMBOL.fullmatch(value), "invalid_symbol")
    return value


def digest(value):
    require(isinstance(value, str) and HEX.fullmatch(value), "invalid_digest")
    return value


def amount(value, *, positive=False):
    require(isinstance(value, str) and AMOUNT.fullmatch(value), "invalid_decimal")
    whole, _, fraction = value.partition(".")
    whole = whole.lstrip("0") or "0"
    fraction = fraction.rstrip("0")
    normalized = whole + ("." + fraction if fraction else "")
    require(not positive or normalized != "0", "nonpositive_decimal")
    return normalized


def enum(value, options):
    require(value in options, "unsupported_enum")
    return value


def object_list(value, maximum):
    require(isinstance(value, list) and len(value) <= maximum, "invalid_row_count")
    require(all(isinstance(item, dict) for item in value), "invalid_row")
    return value


def unique_sorted(rows, field):
    require(len({row[field] for row in rows}) == len(rows), "duplicate_identity")
    return sorted(rows, key=lambda row: row[field])


def timestamp(value, observed_ms, *, allow_zero=False):
    return integer(value, 0 if allow_zero else 1, observed_ms + MAX_CLOCK_SKEW_MS)


def normalize_balances(rows):
    result = []
    for row in object_list(rows, MAX_BALANCES):
        result.append(
            {
                "asset": asset(row["asset"]),
                "free": amount(row["free"]),
                "locked": amount(row["locked"]),
            }
        )
    result = unique_sorted(result, "asset")
    return [row for row in result if row["free"] != "0" or row["locked"] != "0"]


def normalize_account(raw, secret, observed_ms):
    require(isinstance(raw, dict) and raw.get("accountType") == "SPOT", "not_spot_account")
    uid = integer(raw["uid"], 1)
    # A keyed reference avoids saving the raw account UID or API key. A key
    # rotation deliberately requires a new independently reviewed baseline.
    reference = hmac.new(
        secret.encode("ascii"), f"paper-testnet-uid-v1:{uid}".encode("ascii"), hashlib.sha256
    ).hexdigest()
    return {
        "account_ref": reference,
        "account_update_ms": timestamp(raw["updateTime"], observed_ms, allow_zero=True),
        "account_flags": {
            name: boolean(raw[name]) for name in ("canTrade", "canWithdraw", "canDeposit")
        },
        "balances": normalize_balances(raw["balances"]),
    }


def normalize_orders(rows, requested_symbol, observed_ms):
    result = []
    for row in object_list(rows, MAX_ORDERS):
        require(row["symbol"] == requested_symbol, "order_symbol_mismatch")
        original = amount(row["origQty"], positive=True)
        filled = amount(row["executedQty"])
        status = enum(row["status"], OPEN_STATUSES)
        require(Decimal(filled) < Decimal(original), "invalid_open_order_quantity")
        if status == "NEW":
            require(filled == "0", "invalid_open_order_status")
        if status == "PARTIALLY_FILLED":
            require(filled != "0", "invalid_open_order_status")
        created = timestamp(row["time"], observed_ms)
        updated = timestamp(row["updateTime"], observed_ms)
        require(created <= updated, "regressing_order_time")
        result.append(
            {
                "order_id": integer(row["orderId"]),
                "side": enum(row["side"], ("BUY", "SELL")),
                "type": enum(row["type"], ORDER_TYPES),
                "status": status,
                "price": amount(row["price"]),
                "original_qty": original,
                "filled_qty": filled,
                "cumulative_quote_qty": amount(row["cummulativeQuoteQty"]),
                "stop_price": amount(row["stopPrice"]),
                "iceberg_qty": amount(row["icebergQty"]),
                "created_ms": created,
                "updated_ms": updated,
            }
        )
    return unique_sorted(result, "order_id")


def normalize_trades(rows, requested_symbol, observed_ms, limit):
    result = []
    for row in object_list(rows, limit):
        require(row["symbol"] == requested_symbol, "trade_symbol_mismatch")
        result.append(
            {
                "trade_id": integer(row["id"]),
                "order_id": integer(row["orderId"]),
                "price": amount(row["price"], positive=True),
                "qty": amount(row["qty"], positive=True),
                "quote_qty": amount(row["quoteQty"], positive=True),
                "fee": amount(row["commission"]),
                "fee_asset": asset(row["commissionAsset"]),
                "time_ms": timestamp(row["time"], observed_ms),
                "buyer": boolean(row["isBuyer"]),
                "maker": boolean(row["isMaker"]),
            }
        )
    return unique_sorted(result, "trade_id")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused("redirect_refused")


class TestnetReader:
    """Allowlisted GET only; no external base URL or generic signed transport."""

    def __init__(self, key, secret, *, opener=None, clock=now_ms):
        require(isinstance(key, str) and KEY.fullmatch(key), "invalid_testnet_key")
        require(isinstance(secret, str) and KEY.fullmatch(secret), "invalid_testnet_secret")
        self.key = key
        self.secret = secret
        self.opener = opener or build_opener(ProxyHandler({}), NoRedirect())
        self.clock = clock

    def get(
        self,
        route,
        requested_symbol=None,
        limit=None,
        *,
        start_ms=None,
        end_ms=None,
        all_symbols=False,
    ):
        require(route in ROUTES, "unsupported_route")
        require(type(all_symbols) is bool, "invalid_all_symbols_flag")
        params = {}
        if all_symbols:
            require(route == "openOrders" and requested_symbol is None, "unexpected_all_symbols")
        elif route in ("openOrders", "myTrades"):
            params["symbol"] = symbol(requested_symbol)
        else:
            require(requested_symbol is None, "unexpected_symbol")
        window = start_ms is not None or end_ms is not None
        if window:
            require(route == "myTrades", "unexpected_trade_window")
            start = integer(start_ms, 1)
            end = integer(end_ms, start)
            require(end - start < MAX_WINDOW_MS, "trade_window_too_large")
            require(end < self.clock(), "future_trade_window")
            params["startTime"] = start
            params["endTime"] = end
        if route == "myTrades":
            params["limit"] = integer(limit, 1, MAX_WINDOW_TRADES if window else MAX_TRADES)
        else:
            require(limit is None, "unexpected_limit")
        return self._read(route, params)

    def query_order(self, requested_symbol, order_id):
        """A dedicated signed GET for an explicitly identified order."""
        return self._read(
            "order", {"symbol": symbol(requested_symbol), "orderId": integer(order_id)}
        )

    def _read(self, route, params):
        require(route in (*ROUTES, "order"), "unsupported_read_route")
        headers = {"Accept": "application/json"}
        if route != "time":
            params["recvWindow"] = 5000
            params["timestamp"] = integer(self.clock(), 1)
            query = urlencode(params)
            signature = hmac.new(
                self.secret.encode("ascii"), query.encode("ascii"), hashlib.sha256
            ).hexdigest()
            query += "&signature=" + signature
            headers["X-MBX-APIKEY"] = self.key
        else:
            query = ""
        url = f"{HOST}/api/v3/{route}" + (f"?{query}" if query else "")
        try:
            with self.opener.open(Request(url, method="GET", headers=headers), timeout=10) as res:
                require(res.status == 200, "testnet_http_refused")
                body = res.read(MAX_RESPONSE + 1)
            require(len(body) <= MAX_RESPONSE, "oversized_testnet_response")
            result = decode(body)
            require(not (isinstance(result, dict) and "code" in result), "testnet_api_refused")
            return result
        except Exception:
            # Never expose signed URLs, secrets, raw responses or broker errors.
            raise Refused("testnet_read_refused") from None

    def check_clock(self):
        before = integer(self.clock(), 1)
        raw = self.get("time")
        after = integer(self.clock(), before)
        require(isinstance(raw, dict), "invalid_testnet_clock")
        server = integer(raw["serverTime"], 1)
        require(after - before <= 5000, "testnet_clock_latency")
        require(
            before - MAX_CLOCK_SKEW_MS <= server <= after + MAX_CLOCK_SKEW_MS, "testnet_clock_skew"
        )
        return after

    def round(self, requested_symbol, limit):
        account = normalize_account(self.get("account"), self.secret, self.clock())
        orders = normalize_orders(
            self.get("openOrders", requested_symbol), requested_symbol, self.clock()
        )
        trades = normalize_trades(
            self.get("myTrades", requested_symbol, limit), requested_symbol, self.clock(), limit
        )
        return {**account, "open_orders": orders, "recent_trades": trades}

    def capture(self, requested_symbol, limit=MAX_TRADES):
        requested_symbol = symbol(requested_symbol)
        limit = integer(limit, 1, MAX_TRADES)
        start = self.check_clock()
        first = self.round(requested_symbol, limit)
        second = self.round(requested_symbol, limit)
        end = self.check_clock()
        require(0 <= end - start <= MAX_CAPTURE_MS, "capture_time_budget")
        require(first == second, "observations_changed_during_capture")
        return {
            "version": 1,
            "mode": MODE,
            "live_orders_enabled": False,
            "safe_to_submit": False,
            "key_permissions_verified": False,
            "history_complete": False,
            "atomic_broker_snapshot": False,
            "observation": "two_equal_normalized_reads",
            "symbol": requested_symbol,
            "trade_limit": limit,
            "started_ms": start,
            "finished_ms": end,
            **second,
        }


def validate_snapshot(data):
    """Strict schema of retained evidence; local files do not prove authentication."""
    fields = {
        "version",
        "mode",
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
        "observation",
        "symbol",
        "trade_limit",
        "started_ms",
        "finished_ms",
        "account_ref",
        "account_update_ms",
        "account_flags",
        "balances",
        "open_orders",
        "recent_trades",
    }
    require(isinstance(data, dict) and set(data) == fields, "invalid_snapshot_schema")
    require(
        type(data["version"]) is int and data["version"] == 1 and data["mode"] == MODE,
        "wrong_snapshot_mode",
    )
    for field in (
        "live_orders_enabled",
        "safe_to_submit",
        "key_permissions_verified",
        "history_complete",
        "atomic_broker_snapshot",
    ):
        require(data[field] is False, "invalid_snapshot_safety_flag")
    require(data["observation"] == "two_equal_normalized_reads", "invalid_observation")
    requested_symbol = symbol(data["symbol"])
    limit = integer(data["trade_limit"], 1, MAX_TRADES)
    start = integer(data["started_ms"], 1)
    end = integer(data["finished_ms"], start)
    require(end - start <= MAX_CAPTURE_MS, "invalid_capture_duration")
    digest(data["account_ref"])
    timestamp(data["account_update_ms"], end, allow_zero=True)
    flags = data["account_flags"]
    require(
        isinstance(flags, dict) and set(flags) == {"canTrade", "canWithdraw", "canDeposit"},
        "invalid_account_flags",
    )
    for value in flags.values():
        boolean(value)
    require(normalize_balances(data["balances"]) == data["balances"], "noncanonical_balances")
    orders = []
    for row in object_list(data["open_orders"], MAX_ORDERS):
        orders.append(
            {
                "symbol": requested_symbol,
                "orderId": row["order_id"],
                "side": row["side"],
                "type": row["type"],
                "status": row["status"],
                "price": row["price"],
                "origQty": row["original_qty"],
                "executedQty": row["filled_qty"],
                "cummulativeQuoteQty": row["cumulative_quote_qty"],
                "stopPrice": row["stop_price"],
                "icebergQty": row["iceberg_qty"],
                "time": row["created_ms"],
                "updateTime": row["updated_ms"],
            }
        )
    require(
        normalize_orders(orders, requested_symbol, end) == data["open_orders"],
        "noncanonical_orders",
    )
    trades = []
    for row in object_list(data["recent_trades"], limit):
        trades.append(
            {
                "symbol": requested_symbol,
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
        )
    require(
        normalize_trades(trades, requested_symbol, end, limit) == data["recent_trades"],
        "noncanonical_trades",
    )
    return data


def delta_counts(expected, observed, key):
    left = {row[key]: row for row in expected}
    right = {row[key]: row for row in observed}
    return {
        "missing": len(left.keys() - right.keys()),
        "unexpected": len(right.keys() - left.keys()),
        "changed": sum(left[k] != right[k] for k in left.keys() & right.keys()),
    }


def compare(expected, observed, *, clock=now_ms, max_age_ms=120_000):
    expected = validate_snapshot(expected)
    observed = validate_snapshot(observed)
    require(
        all(expected[key] == observed[key] for key in ("account_ref", "symbol", "trade_limit")),
        "account_or_scope_mismatch",
    )
    require(
        expected["finished_ms"] <= observed["started_ms"], "overlapping_or_reversed_observations"
    )
    require(
        expected["account_update_ms"] <= observed["account_update_ms"], "account_time_regressed"
    )
    age = integer(clock(), 1) - observed["finished_ms"]
    require(0 <= age <= integer(max_age_ms, 1000, 600_000), "stale_or_future_observation")
    findings = {
        "balances": delta_counts(expected["balances"], observed["balances"], "asset"),
        "open_orders": delta_counts(expected["open_orders"], observed["open_orders"], "order_id"),
        "recent_trades": delta_counts(
            expected["recent_trades"], observed["recent_trades"], "trade_id"
        ),
    }
    changed_flags = expected["account_flags"] != observed["account_flags"]
    matches = not changed_flags and not any(any(group.values()) for group in findings.values())
    return {
        "version": 1,
        "mode": "offline_testnet_snapshot_comparison",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "authentication_reverified": False,
        "full_ledger_reconciled": False,
        "scope_matches": matches,
        "scope": "nonzero_balances_all_assets_open_orders_and_recent_trades_one_symbol",
        "history_complete": False,
        "account_flags_changed": changed_flags,
        "differences": findings,
        "observed_age_ms": age,
    }


def evidence_file_identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def read_evidence_bytes(path, expected_hash=None):
    """Bounded descriptor read: refuse links, special files and changed identities."""
    path = Path(path)
    if expected_hash is not None:
        digest(expected_hash)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe_snapshot_file")
    require(0 < info.st_size <= MAX_FILE, "oversized_or_empty_snapshot")
    require(
        hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_NONBLOCK"),
        "safe_evidence_open_unavailable",
    )
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(descriptor)
        identity = evidence_file_identity(info)
        require(evidence_file_identity(opened) == identity, "snapshot_identity_changed")
        raw = bytearray()
        while len(raw) <= MAX_FILE:
            block = os.read(descriptor, min(65536, MAX_FILE + 1 - len(raw)))
            if not block:
                break
            raw.extend(block)
        require(len(raw) == info.st_size, "snapshot_size_changed")
        require(
            evidence_file_identity(os.fstat(descriptor)) == identity
            and evidence_file_identity(path.lstat()) == identity,
            "snapshot_identity_changed",
        )
    finally:
        os.close(descriptor)
    if expected_hash is not None:
        require(hashlib.sha256(raw).hexdigest() == expected_hash, "snapshot_digest_mismatch")
    return bytes(raw)


def read_snapshot(path, expected_hash=None):
    raw = read_evidence_bytes(path, expected_hash)
    result = validate_snapshot(decode(raw))
    require(canonical(result) == raw, "noncanonical_snapshot")
    return result


def preflight_destination(path):
    """Refuse invalid or occupied destinations before accessing an account."""
    path = Path(path)
    parent = path.parent.resolve(strict=True)
    require(parent.is_dir(), "invalid_snapshot_directory")
    destination = parent / path.name
    require(not os.path.lexists(destination), "snapshot_destination_exists")
    require(os.access(parent, os.W_OK | os.X_OK), "snapshot_directory_not_writable")
    return destination


def publish(path, value):
    """Write private fsynced evidence and publish exclusively; no overwrite."""
    path = preflight_destination(path)
    raw = canonical(value)
    require(len(raw) <= MAX_FILE, "oversized_snapshot")
    fd, name = tempfile.mkstemp(prefix=".testnet-evidence-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(name, path)
        os.unlink(name)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if os.path.lexists(name):
            os.unlink(name)
    return hashlib.sha256(raw).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    capture = sub.add_parser("capture")
    capture.add_argument("--allow-testnet-readonly", action="store_true", required=True)
    capture.add_argument("--symbol", required=True)
    capture.add_argument("--trade-limit", type=int, default=MAX_TRADES)
    capture.add_argument("--output", required=True, type=Path)
    review = sub.add_parser("compare")
    review.add_argument("--expected", required=True, type=Path)
    review.add_argument("--expected-sha256", required=True)
    review.add_argument("--observed", required=True, type=Path)
    review.add_argument("--observed-sha256", required=True)
    review.add_argument("--max-age-ms", type=int, default=120_000)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            destination = preflight_destination(args.output)
            reader = TestnetReader(
                os.environ.get("BINANCE_TESTNET_API_KEY"),
                os.environ.get("BINANCE_TESTNET_API_SECRET"),
            )
            result = validate_snapshot(reader.capture(args.symbol, args.trade_limit))
            receipt = {
                "mode": MODE,
                "live_orders_enabled": False,
                "safe_to_submit": False,
                "snapshot_sha256": publish(destination, result),
                "balance_count": len(result["balances"]),
                "open_order_count": len(result["open_orders"]),
                "recent_trade_count": len(result["recent_trades"]),
            }
            print(canonical(receipt).decode("ascii"))
            return 0
        expected = read_snapshot(args.expected, args.expected_sha256)
        observed = read_snapshot(args.observed, args.observed_sha256)
        report = compare(expected, observed, max_age_ms=args.max_age_ms)
        report.update(
            expected_sha256=args.expected_sha256,
            observed_sha256=args.observed_sha256,
            input_digests_verified=True,
        )
        print(canonical(report).decode("ascii"))
        return 0 if report["scope_matches"] else 2
    except Exception:
        print("Testnet read-only operation refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
