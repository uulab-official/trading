"""Re-audit a retained paired PAPER study and create a private offline HTML report."""

import argparse
import html
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive
from tools import paper_cost_comparison as comparison
from tools import paper_research_review as gate


def audit(directory, plan_sha, summary_sha):
    """Recompute the comparison; require separately retained external digests."""
    directory = Path(directory)
    gate.require(directory.is_dir() and not directory.is_symlink(), "unsafe_pair_directory")
    plan = gate.read_pinned(directory / "pair-plan.json", plan_sha)
    saved = gate.read_pinned(directory / "pair-summary.json", summary_sha)
    gate.require(
        type(plan["version"]) is int
        and plan["version"] == 1
        and plan["mode"] == "paired_public_paper_cost_plan"
        and plan["live_orders_enabled"] is False
        and plan["safe_to_submit"] is False
        and type(plan["extended_holdout"]) is bool
        and saved["pair_plan_sha256"] == plan_sha,
        "invalid_pair_plan",
    )
    policy = gate.validate_policy(plan["policy"])
    gate.digest(plan["binary_sha256"])
    gate.digest(plan["policy_file_sha256"])
    gate.require(set(plan["profiles"]) == {"baseline", "doubled_cost"}, "invalid_pair_profiles")
    suites = []
    for profile, folder, key in (
        ("baseline", "baseline", "baseline_sha256"),
        ("doubled_cost", "stress", "stress_sha256"),
    ):
        root = directory / folder
        gate.require(root.is_dir() and not root.is_symlink(), "unsafe_suite_directory")
        suite = comparison.read_retained_suite(root / "suite-summary.json", saved[key], profile)
        extended = suite["mode"] == "fixed_extended_holdout_public_paper_research"
        gate.require(
            suite["binary_sha256"] == plan["binary_sha256"]
            and suite["policy_file_sha256"] == plan["policy_file_sha256"]
            and suite["review"]["policy"] == policy
            and extended == plan["extended_holdout"],
            "pair_suite_plan_mismatch",
        )
        expected = {
            field: suite[field] for field in ("template_sha256", "fee_bps", "slippage_bps")
        }
        gate.require(plan["profiles"][profile] == expected, "pair_cost_plan_mismatch")
        windows = [
            {
                "development_start": row["development_start"],
                "development_days": row["development_days"],
                "holdout_date": row["holdout_date"],
                "holdout_days": row.get("holdout_days", 1),
            }
            for row in suite["windows"]
        ]
        gate.require(windows == plan["windows"], "pair_window_plan_mismatch")
        suites.append(suite)
    report = comparison.compare(*suites)
    report.update(
        {
            "pair_plan_sha256": plan_sha,
            "baseline_sha256": saved["baseline_sha256"],
            "stress_sha256": saved["stress_sha256"],
            "retained_plan_and_window_files_verified": True,
            "both_profiles_completed": True,
            "binary_sha256": plan["binary_sha256"],
            "policy_file_sha256": plan["policy_file_sha256"],
        }
    )
    gate.require(archive.canonical(report) == archive.canonical(saved), "pair_summary_mismatch")
    return {**report, "pair_summary_sha256": summary_sha, "market": policy["symbol"]}


def esc(value):
    return html.escape(str(value), quote=True)


def percent(bps):
    if bps is None:
        return "—"
    whole, fraction = divmod(abs(bps), 100)
    return f"{'-' if bps < 0 else '+' if bps > 0 else ''}{whole}.{fraction:02d}%"


def metric(row, field):
    return row[field] if row is not None else None


def render(report):
    """Render only re-audited summaries; never present a broker or live account."""
    if (
        report.get("mode") != "offline_matched_paper_cost_comparison"
        or report.get("decision") not in ("blocked", "diagnostic_only_further_review")
        or report.get("retained_plan_and_window_files_verified") is not True
        or report.get("both_profiles_completed") is not True
        or any(
            report.get(key) is not False
            for key in ("live_orders_enabled", "safe_to_submit", "operational_approval")
        )
    ):
        raise ValueError("Only audited paper research is supported")
    rows = []
    for window in report["windows"]:
        baseline, stress = window["baseline"], window["stress"]
        values = (
            window["holdout_date"],
            window["baseline_strategy"] or "—",
            percent(metric(baseline, "return_bps")),
            percent(metric(baseline, "max_sampled_drawdown_bps")),
            metric(baseline, "fills"),
            window["stress_strategy"] or "—",
            percent(metric(stress, "return_bps")),
            percent(metric(stress, "max_sampled_drawdown_bps")),
            metric(stress, "fills"),
            window["pipeline_return_delta_bps"],
        )
        rows.append(
            "<tr>"
            + "".join(f"<td>{esc(v if v is not None else '—')}</td>" for v in values)
            + "</tr>"
        )
    reasons = "".join(f"<li>{esc(reason)}</li>" for reason in report["reasons"])
    details = "".join(
        f"<li><strong>{esc(row['holdout_date'])}</strong> · 기본: "
        f"{esc(', '.join(row['baseline_reasons']) or '없음')} · 비용 상승: "
        f"{esc(', '.join(row['stress_reasons']) or '없음')}</li>"
        for row in report["windows"]
    )
    decision = "연구 기준 미충족" if report["decision"] == "blocked" else "추가 독립 검토 후보"
    costs = []
    for title, key in (("기본 비용", "baseline_cost_bps"), ("상승 비용", "stress_cost_bps")):
        cost = report[key]
        costs.append(
            f"<article><h2>{title}</h2><strong>{percent(cost['fee'] + cost['slippage'])}</strong>"
            f"<p>수수료 {cost['fee']}bp · 슬리피지 {cost['slippage']}bp / 편도 가정</p></article>"
        )
    return f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>UULAB Trading · 연구 검토</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f6f8;color:#182234;font:15px system-ui,sans-serif}}
main{{max-width:1180px;margin:auto;padding:32px 20px}}h1{{font-size:26px;margin:8px 0}}
h2{{font-size:16px}}p,li{{line-height:1.6;color:#526078}}.eyebrow{{font-size:12px;letter-spacing:2px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}
article,section{{background:white;border:1px solid #e1e5eb;border-radius:12px;padding:20px;margin-top:16px}}
article strong{{font-size:25px;font-variant-numeric:tabular-nums}}.scroll{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;white-space:nowrap}}
th,td{{text-align:right;padding:12px 8px;border-bottom:1px solid #e1e5eb}}th{{color:#526078;font-size:12px}}
th:first-child,td:first-child{{text-align:left}}code{{overflow-wrap:anywhere;font-size:12px}}
.notice{{border-left:3px solid #9a5a16;padding-left:12px}}ul{{padding-left:22px}}
</style></head><body><main><div class="eyebrow">UULAB / PAPER RESEARCH</div>
<h1>{esc(report['market'])} 비용 민감도 연구</h1><p class="notice">{decision} · 실거래 비활성화.
과거 모의 결과이며 실제 수익, 계좌 상태 또는 운영 승인을 뜻하지 않습니다.</p>
<div class="cards">{''.join(costs)}</div><section><h2>기간별 독립 검증 결과</h2>
<div class="scroll"><table><thead><tr><th>검증 시작일 (UTC)</th><th>기본 전략</th><th>순수익률</th>
<th>낙폭</th><th>체결</th><th>상승 비용 전략</th><th>순수익률</th><th>낙폭</th><th>체결</th>
<th>차이 (bp)</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p>각 기간은 독립 초기 자본을 사용합니다. 차이는 두 연구 파이프라인의 차이이며,
동일 주문의 인과적 비용 효과 또는 누적 수익률이 아닙니다. — 는 누락된 결과입니다.</p></section>
<section><h2>검토 결과 및 차단 사유</h2><ul>{reasons or '<li>추가 독립 검토 필요</li>'}</ul>
<ul>{details}</ul></section><section><h2>검증 증빙</h2>
<p>계획 및 요약 파일 재검증 · 원시 시장 데이터와 실제 브로커 체결은 재감사하지 않았습니다.</p>
<p>계획 SHA-256: <code>{esc(report['pair_plan_sha256'])}</code></p>
<p>요약 SHA-256: <code>{esc(report['pair_summary_sha256'])}</code></p></section>
<p>로컬 정적 보고서 · 외부 요청, 주문 버튼, 실시간 잔고 없음</p></main></body></html>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--expected-plan-sha256", required=True)
    parser.add_argument("--expected-summary-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = audit(args.directory, args.expected_plan_sha256, args.expected_summary_sha256)
        target = args.output.parent.resolve(strict=True) / args.output.name
        history.write_new(target, render(report).encode("utf-8"))
        history.sync_directory(target.parent)
        print(archive.canonical(report))
        return 2 if report["decision"] == "blocked" else 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        print("Offline paired research report refused; no strategy approved.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
