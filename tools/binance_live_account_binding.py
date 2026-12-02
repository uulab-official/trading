"""Local GET-only cross-key account identity review for retained spot evidence.

Never sends an order, writes an intent, or retains a raw exchange UID or secret.
The resulting binding is still a local assertion, not independently signed evidence.
"""

import argparse
import hmac
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_fifo_review as fifo
from tools import binance_live_risk_snapshot as snapshot
from tools import binance_live_spot_draft as live
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk


def require(condition, reason):
    broker.require(condition, reason)


def review_binding(trading, readonly, ledger, capture, *, manifest_sha, capture_sha):
    require(
        isinstance(trading, live.ReadOnlyEvidenceClient)
        and isinstance(readonly, snapshot.ReadOnlyClient),
        "readonly_transport_required",
    )
    require(
        not hmac.compare_digest(trading.key, readonly.key)
        and not hmac.compare_digest(trading.secret, readonly.secret),
        "distinct_keys_required",
    )
    require(
        ledger["mode"] == "offline_spot_fifo_review"
        and ledger["manifest_sha256"] == broker.digest(manifest_sha)
        and ledger["safe_to_submit"] is False
        and ledger["balance_chain_matches"] is True
        and capture["mode"] == "draft_live_readonly_risk_capture"
        and capture["safe_to_submit"] is False,
        "invalid_retained_inputs",
    )
    broker.digest(capture_sha)
    trade_ref = broker.digest(ledger["account_ref"])
    read_ref = broker.digest(capture["state"]["account_ref"])
    require(trade_ref != read_ref, "distinct_account_references_required")

    started = trading.check_clock()

    def check_budget():
        current = broker.integer(trading.clock(), started)
        require(current - started <= broker.MAX_CAPTURE_MS, "binding_capture_budget")
        other = broker.integer(readonly.clock(), 1)
        require(abs(current - other) <= broker.MAX_CLOCK_SKEW_MS, "binding_clock_mismatch")

    def observe(client, ref, permissions):
        check_budget()
        require(client.permissions() == permissions, "binding_key_permissions")
        uid, account = client._account_with_uid()
        check_budget()
        balance.validate_account(account, client.clock())
        require(account["account_ref"] == ref, "binding_reference_mismatch")
        require(client._request("GET", "/api/v3/openOrders") == [], "binding_open_orders")
        check_budget()
        return uid, {name: value for name, value in account.items() if name != "account_ref"}

    readonly.check_clock()
    first_trade = observe(trading, trade_ref, live.PERMISSIONS)
    first_read = observe(readonly, read_ref, snapshot.READONLY_PERMISSIONS)
    second_trade = observe(trading, trade_ref, live.PERMISSIONS)
    second_read = observe(readonly, read_ref, snapshot.READONLY_PERMISSIONS)
    trading.check_clock()
    readonly.check_clock()
    check_budget()
    require(
        first_trade[0] == first_read[0] == second_trade[0] == second_read[0],
        "binding_exchange_uid_mismatch",
    )
    require(first_trade == first_read == second_trade == second_read, "binding_account_changed")
    # Preserve the existing assertion schema. Offline readers cannot independently
    # authenticate these local observations, even if the local GETs succeeded.
    return {
        "version": 1,
        "mode": "operator_asserted_spot_account_binding",
        "fifo_account_ref": trade_ref,
        "readonly_account_ref": read_ref,
        "manifest_sha256": manifest_sha,
        "capture_sha256": capture_sha,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live-readonly", required=True, action="store_true")
    for name in ("manifest", "capture", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("manifest-sha256", "capture-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    try:
        target = broker.preflight_destination(args.output)
        ledger = fifo.read_manifest(args.manifest, args.manifest_sha256)
        capture = risk.read_pinned(args.capture, args.capture_sha256)
        trading = live.ReadOnlyEvidenceClient(
            os.environ.get("BINANCE_LIVE_API_KEY"),
            os.environ.get("BINANCE_LIVE_API_SECRET"),
        )
        readonly = snapshot.ReadOnlyClient(
            os.environ.get("BINANCE_LIVE_READONLY_API_KEY"),
            os.environ.get("BINANCE_LIVE_READONLY_API_SECRET"),
        )
        binding = review_binding(
            trading,
            readonly,
            ledger,
            capture,
            manifest_sha=args.manifest_sha256,
            capture_sha=args.capture_sha256,
        )
        digest = broker.publish(target, binding)
        print(
            broker.canonical(
                {
                    "binding_sha256": digest,
                    "local_cross_key_observation_matched": True,
                    "independent_source_authentication": False,
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception:
        print("Read-only account binding refused; no order was sent.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
