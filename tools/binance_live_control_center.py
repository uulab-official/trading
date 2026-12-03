"""Private offline control center for retained read-only spot risk evidence.

Recompute the archived strategy review; never access a broker or enable orders.
The displayed account and equity data are retained observations, not live state.
"""

import argparse
import html
import os
import sys
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_live_balance_review as balance
from tools import binance_live_risk_snapshot as snapshot
from tools import binance_public_archive as archive
from tools import binance_testnet_readonly as broker
from tools import spot_signal_risk_review as risk

CAPTURE_FIELDS = {
    "version",
    "mode",
    "started_ms",
    "finished_ms",
    "state",
    "account_reads_equal",
    "readonly_key_permissions_checked",
    "all_symbol_open_orders_empty",
    "account_read_source",
    "mark_source",
    "funding_flows_verified",
    "equity_baseline_verified",
    "atomic_broker_snapshot",
    "market_price_executable",
    "live_orders_enabled",
    "safe_to_submit",
    "policy_sha256",
    "baseline_sha256",
    "review",
}


def require(condition, reason):
    broker.require(condition, reason)


def audit_capture(receipt, policy, baseline, window, *, policy_sha, baseline_sha, now):
    """Recompute at the original review timestamp, and classify current freshness separately."""
    require(isinstance(receipt, dict) and set(receipt) == CAPTURE_FIELDS, "invalid_capture_schema")
    require(
        type(receipt["version"]) is int
        and receipt["version"] == 1
        and receipt["mode"] == "draft_live_readonly_risk_capture",
        "invalid_capture_mode",
    )
    for key in (
        "account_reads_equal",
        "readonly_key_permissions_checked",
        "all_symbol_open_orders_empty",
    ):
        require(receipt[key] is True, "invalid_capture_observation")
    for key in (
        "funding_flows_verified",
        "equity_baseline_verified",
        "atomic_broker_snapshot",
        "market_price_executable",
        "live_orders_enabled",
        "safe_to_submit",
    ):
        require(receipt[key] is False, "invalid_capture_safety_flag")
    require(
        receipt["account_read_source"] == "signed_spot_account"
        and receipt["mark_source"] == "public_recent_trade_exchange_timestamp",
        "invalid_capture_sources",
    )
    require(
        receipt["policy_sha256"] == broker.digest(policy_sha)
        and receipt["baseline_sha256"] == broker.digest(baseline_sha),
        "capture_input_digest_mismatch",
    )
    policy = risk.policy_check(policy)
    started = broker.integer(receipt["started_ms"], 1)
    finished = broker.integer(receipt["finished_ms"], started)
    require(
        finished - started <= min(broker.MAX_CAPTURE_MS, policy["max_age_ms"]),
        "capture_budget",
    )
    state = receipt["state"]
    saved = receipt["review"]
    evaluated = broker.integer(saved["as_of_ms"], finished)
    require(finished == state["as_of_ms"], "capture_state_time_mismatch")
    require(evaluated <= broker.integer(now, 1), "future_review")
    snapshot.baseline_check(baseline, state["account_ref"], started)
    snapshot.baseline_check(baseline, state["account_ref"], finished)
    require(
        state["day_start_equity"] == baseline["day_start_equity"]
        and state["peak_equity"] == baseline["peak_equity"]
        and state["operator_stop"] is False,
        "capture_baseline_mismatch",
    )
    terms = saved["order_preview"]
    recomputed = risk.review(
        window,
        policy,
        state,
        side=terms["side"],
        quantity=terms["quantity"],
        limit_price=terms["limit_price"],
        now=evaluated,
    )
    require(broker.canonical(recomputed) == broker.canonical(saved), "review_replay_mismatch")
    prices = risk.state_check(state, policy, evaluated)
    rows = []
    equity = Fraction(0)
    for row in state["balances"]:
        quantity = Fraction(row["free"]) + Fraction(row["locked"])
        price = Fraction(1) if row["asset"] == "USDT" else prices[row["asset"]]
        value = quantity * price
        equity += value
        rows.append(
            {
                **row,
                "mark": display_amount(price),
                "estimated_value_usdt": display_amount(value),
            }
        )
    age = now - evaluated
    stale = (
        now - finished > policy["max_age_ms"]
        or now - saved["signal"]["last_close_ms"] > policy["max_age_ms"]
        or any(now - mark["observed_ms"] > policy["max_age_ms"] for mark in state["marks"])
        or risk.utc_day(now) != state["utc_day"]
        or window["archive_observation"]["newer_bars_present"]
        or window["archive_observation"]["stopped"]
        or window["archive_observation"]["status"] != "caught_up"
    )
    status = "historical_only" if stale else "retained_recent_observation"
    return {
        "mode": "offline_live_spot_control_center",
        "status": status,
        "as_of_ms": evaluated,
        "report_age_ms": age,
        "account_ref": state["account_ref"],
        "market": saved["signal"]["symbol"],
        "quote_asset": "USDT",
        "estimated_equity_usdt": display_amount(equity),
        "balances": rows,
        "unresolved_orders_at_capture": state["unresolved_orders"],
        "risk_review": recomputed,
        "policy": policy,
        "policy_sha256": policy_sha,
        "baseline_sha256": baseline_sha,
        "archive_observation": window["archive_observation"],
        "review_recomputed": True,
        "retained_capture_authenticated": False,
        "current_account_verified": False,
        "funding_flows_verified": False,
        "realized_profit_verified": False,
        "live_orders_enabled": False,
        "safe_to_submit": False,
    }


def display_amount(value):
    """Display up to eight decimals, rounding toward zero only for presentation."""
    scale = 10**8
    units = int(Fraction(value) * scale)
    return balance.decimal_text(Fraction(units, scale))


def retained_window(path, receipt, policy):
    """Use the historical candle prefix ending at the recorded bar.

    The current archive may have advanced. Verify the original prefix hash
    separately, not just the newest archive head.
    """
    expected = broker.digest(receipt["review"]["signal"]["archive_head_sha256"])
    end = broker.integer(receipt["review"]["signal"]["last_open_ms"], 1)
    path = archive.existing_archive(path)
    with archive.connection(path, readonly=True) as db:
        db.execute("BEGIN")
        cfg, meta, last = archive.audit(db)
        require(last is not None and end <= last[0], "missing_retained_signal_bar")
        row = db.execute("SELECT hash FROM bars WHERE open_ms=?", (end,)).fetchone()
        require(row is not None and row[0] == expected, "retained_archive_prefix_mismatch")
        step = archive.INTERVALS[cfg["interval"]]
        count = policy["slow"] + 1
        start = end - (count - 1) * step
        rows = db.execute(
            "SELECT open_ms, open, high, low, close, volume FROM bars "
            "WHERE open_ms BETWEEN ? AND ? ORDER BY open_ms",
            (start, end),
        )
        bars = [dict(row) for row in rows]
        require(len(bars) == count, "incomplete_retained_signal_window")
        return {
            "identity": cfg,
            "archive_head_sha256": expected,
            "bars": bars,
            "archive_observation": {
                "status": meta["status"],
                "stopped": archive.stop_requested(path) or meta["status"] == "halted",
                "newer_bars_present": last[0] > end,
            },
        }


def escape(value):
    return html.escape(str(value), quote=True)


def percent(value):
    if value is None:
        return "—"
    whole, fraction = divmod(abs(value), 100)
    sign = "-" if value < 0 else ""
    return f"{sign}{whole}.{fraction:02d}%"


def performance_section(report, performance):
    if performance is None:
        return ""
    require(
        performance["mode"] == "offline_spot_pnl_review"
        and performance["readonly_account_ref"] == report["account_ref"]
        and performance["as_of_ms"] == report["as_of_ms"]
        and performance["status"] == report["status"]
        and performance["balance_quantities_match"] is True
        and performance["valuation_pnl_identity_matches"] is True
        and performance["operator_asserted_account_binding"] is True
        and performance["same_broker_account_authenticated"] is False
        and performance["actual_profit_verified"] is False
        and performance["future_exit_costs_included"] is False
        and performance["opening_cost_basis_authenticated"] is False
        and performance["period_return_verified"] is False
        and performance["safe_to_submit"] is False
        and performance["live_orders_enabled"] is False,
        "unsafe_performance_report",
    )
    basis = broker.enum(
        performance["return_basis"],
        ("initial_cash", "opening_cost_basis", "unavailable_external_cash_flows"),
    )
    has_funding = basis == "unavailable_external_cash_flows"
    require(
        has_funding == (performance["funding_event_count"] > 0)
        and (performance["indicative_total_return_pct"] is None) == has_funding
        and performance["funding_flows_verified"] is False,
        "invalid_performance_funding",
    )
    return_label = "추정 누적 수익률" if basis == "initial_cash" else "추정 원가 기준 수익률"
    if has_funding:
        return_label = "수익률 (산출 보류)"
    metrics = (
        ("실현손익 (FIFO)", "fifo_realized_pnl_usdt", " USDT"),
        ("미실현손익", "unrealized_pnl_usdt", " USDT"),
        ("합계 손익", "total_pnl_usdt", " USDT"),
        (return_label, "indicative_total_return_pct", "%"),
        ("시작 현금 + 보유 원가", "initial_cost_basis_usdt", " USDT"),
        ("시작 보유 자산 원가", "opening_inventory_cost_usdt", " USDT"),
        ("신고 입금", "deposited_usdt", " USDT"),
        ("신고 출금", "withdrawn_usdt", " USDT"),
        ("신고 순입출금", "net_funding_usdt", " USDT"),
    )

    def metric_value(key, unit):
        value = performance[key]
        return "산출 불가" if value is None else escape(value["display"]) + unit

    cards = "".join(
        f"<article><span>{escape(label)}</span><strong>"
        f"{metric_value(key, unit)}</strong></article>"
        for label, key, unit in metrics
    )
    rows = "".join(
        "<tr>"
        + f"<td>{escape(row['asset'])}</td>"
        + "".join(
            f"<td>{escape(row[key]['display'])}</td>"
            for key in ("quantity", "cost_usdt", "estimated_value_usdt", "unrealized_pnl_usdt")
        )
        + "</tr>"
        for row in performance["positions"]
    )
    fees = "".join(
        f"<li>{escape(asset)}: {escape(value['display'])}</li>"
        for asset, value in performance["fees_by_asset"].items()
    )
    origin_notice = ""
    if performance["origin"] == "operator_supplied_opening_lots":
        origin_notice = (
            "<p>시작 보유 자산 원가는 운영자가 제공했습니다. 원가 대비 손익에는 "
            "검토 시작 전의 가격 변동이 포함될 수 있으며 기간 수익률이 아닙니다. "
            "제3 자산 수수료는 FIFO 장부 원가로 비용 처리합니다.</p>"
        )
    if has_funding:
        origin_notice += (
            "<p>신고된 USDT 입출금은 관측 잔고의 차이와 대조했으며 "
            "손익에서 순입출금을 제외했습니다. 거래소 자금 이동 이력은 인증되지 않았고 "
            "각 입출금 시점의 자산 평가액이 없어 수익률은 산출하지 않습니다.</p>"
        )
    third_fees = "".join(
        f"<li>{escape(asset)}: {escape(value['display'])} USDT</li>"
        for asset, value in performance["third_asset_fee_cost_usdt"].items()
    )
    third_section = ""
    if third_fees:
        third_section = "<h2>제3 자산 수수료 장부 비용</h2><ul>" + third_fees + "</ul>"
    return f"""<section><h2>거래 증빙 기반 손익 추정</h2>
<p class="notice">FIFO 원장과 저장 계좌 수량 일치. 계좌 연결은 운영자 진술에 의존하며
실제 이익, 전체 거래 이력, 외부 자금 흐름은 인증되지 않았습니다.
미래 청산 비용 및 세금은 반영하지 않습니다.</p>
{origin_notice}
<div class="grid">{cards}</div>
<div class="scroll"><table><thead><tr><th>자산</th><th>보유 수량</th>
<th>잔여 원가 (USDT)</th><th>추정 평가액 (USDT)</th><th>미실현손익 (USDT)</th>
</tr></thead><tbody>{rows}</tbody></table></div>
<h2>자산별 누적 수수료 (각 자산 단위)</h2><ul>{fees or '<li>기록된 수수료 없음</li>'}</ul>
{third_section}
<p>표시값은 최대 8자리까지 절삭했습니다. 파일의 해시 일치는 출처 인증을 뜻하지 않습니다.</p>
<p>원장 목록 해시: <code>{escape(performance['manifest_sha256'])}</code></p>
<p>계좌 관측 해시: <code>{escape(performance['capture_sha256'])}</code></p>
</section>"""


def render(report, *, performance=None):
    require(
        report["mode"] == "offline_live_spot_control_center"
        and report["review_recomputed"] is True
        and report["live_orders_enabled"] is False
        and report["safe_to_submit"] is False,
        "unsafe_report",
    )
    reviewed = report["risk_review"]
    metrics = reviewed["risk"]
    cards = (
        ("추정 자산 평가", report["estimated_equity_usdt"] + " USDT"),
        ("일일 손실 (기준값 미검증)", percent(metrics["daily_loss_bps"])),
        ("최대 낙폭 (기준값 미검증)", percent(metrics["drawdown_bps"])),
        ("현재 투자 비중", percent(metrics["current_exposure_bps"])),
        ("예상 전체 투자 비중", percent(metrics["projected_total_exposure_bps"])),
        ("미해결 주문 (관측 시점)", report["unresolved_orders_at_capture"]),
    )
    tiles = "".join(
        f"<article><span>{escape(label)}</span><strong>{escape(value)}</strong></article>"
        for label, value in cards
    )
    rows = "".join(
        "<tr>"
        + "".join(
            f"<td>{escape(row[field])}</td>"
            for field in ("asset", "free", "locked", "mark", "estimated_value_usdt")
        )
        + "</tr>"
        for row in report["balances"]
    )
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in reviewed["reasons"])
    stamp = datetime.fromtimestamp(report["as_of_ms"] / 1000, timezone.utc).isoformat()
    status = "과거 기록 / 오래된 관측"
    if report["status"] == "retained_recent_observation":
        status = "최근 저장 관측"
    decision = "검토 차단" if reviewed["decision"] == "blocked" else "수동 검토 후보"
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>UULAB Trading · Control Center</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f4f6f8;color:#192335;font:14px system-ui,sans-serif}}
main{{max-width:1160px;margin:auto;padding:32px 18px}}h1{{font-size:26px;margin:8px 0}}
h2{{font-size:17px;margin:0 0 14px}}p,li{{color:#516078;line-height:1.6}}
.eyebrow{{font-size:12px;letter-spacing:2px}}.notice{{border-left:3px solid #9a5a16;padding-left:12px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}}
article,section{{background:white;border:1px solid #e1e5ec;border-radius:12px;padding:18px;margin-top:14px}}
article span{{display:block;color:#526078;font-size:12px}}article strong{{display:block;font-size:23px;margin-top:8px;overflow-wrap:anywhere}}
table{{width:100%;border-collapse:collapse;white-space:nowrap;font-variant-numeric:tabular-nums}}
th,td{{text-align:right;border-bottom:1px solid #e1e5ec;padding:11px 8px}}
th:first-child,td:first-child{{text-align:left}}.scroll{{overflow-x:auto}}code{{overflow-wrap:anywhere}}
</style></head><body><main><div class="eyebrow">UULAB / TRADING CONTROL CENTER</div>
<h1>{escape(report['market'])} 운영 검토</h1>
<p>{status} · 기준 시각 {escape(stamp)} · {decision}</p>
<p class="notice">저장된 읽기 전용 자료의 재검토입니다. 현재 계좌, 실제 실현손익,
입출금 보정 또는 실거래 승인을 검증하지 않습니다. 주문 기능은 없습니다.</p>
<div class="grid">{tiles}</div>
<section><h2>자산별 관측 잔고</h2><div class="scroll"><table><thead><tr>
<th>자산</th><th>가용</th><th>잠금</th><th>평가 가격 (USDT)</th><th>추정 평가액 (USDT)</th>
</tr></thead><tbody>{rows}</tbody></table></div>
<p>가격은 과거 체결 관측값이며 주문 가능 가격이 아닙니다. 표시 금액은 최대 8자리입니다.</p></section>
{performance_section(report, performance)}
<section><h2>전략 및 리스크</h2><p>전략 {escape(reviewed['signal']['strategy_id'])} ·
신호 {escape(reviewed['signal']['side'])} · {decision}</p>
<ul>{reasons or '<li>검토 기준 통과 · 주문 승인 아님</li>'}</ul></section>
<section><h2>검증 범위</h2><p>보존 캔들 및 전략 계산 재검토 완료.
저장 자료의 출처 인증, 계좌 실시간 상태, 실제 수익성은 별도 확인이 필요합니다.</p>
<p>계좌 참조: <code>{escape(report['account_ref'])}</code></p>
<p>검토 식별자: <code>{escape(reviewed['review_id'])}</code></p>
<p>검증 캔들 해시: <code>{escape(reviewed['signal']['archive_head_sha256'])}</code></p>
<p>정책 해시: <code>{escape(report['policy_sha256'])}</code></p>
<p>기준값 해시: <code>{escape(report['baseline_sha256'])}</code></p></section>
<p>로컬 정적 HTML · 외부 통신 없음 · 자동매매 승인 없음</p></main></body></html>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("capture", "policy", "baseline", "archive", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("capture-sha256", "policy-sha256", "baseline-sha256"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    try:
        target = broker.preflight_destination(args.output)
        source = archive.existing_archive(args.archive)
        reserved = {
            Path(str(source) + suffix)
            for suffix in ("", "-wal", "-shm", "-journal", ".STOP", ".owner")
        }
        require(target not in reserved, "output_path_conflict")
        receipt = risk.read_pinned(args.capture, args.capture_sha256)
        policy = risk.policy_check(risk.read_pinned(args.policy, args.policy_sha256))
        baseline = risk.read_pinned(args.baseline, args.baseline_sha256)
        window = retained_window(source, receipt, policy)
        report = audit_capture(
            receipt,
            policy,
            baseline,
            window,
            policy_sha=args.policy_sha256,
            baseline_sha=args.baseline_sha256,
            now=broker.now_ms(),
        )
        # Exclusive private publication: never overwrite the retained evidence.
        raw = render(report).encode("utf-8")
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
        print(
            broker.canonical(
                {
                    "status": report["status"],
                    "review_recomputed": True,
                    "safe_to_submit": False,
                }
            ).decode("ascii")
        )
        return 0
    except Exception:
        print(
            "Offline control center refused invalid evidence; no order was sent.", file=sys.stderr
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
