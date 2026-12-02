"""Run paired public historical PAPER studies and retain their cost comparison.

No authenticated requests, broker orders, strategy promotion or live operation.
"""

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import binance_history_evidence as history
from tools import binance_public_archive as archive
from tools import binance_public_research_suite as research
from tools import binance_public_research_trial as study
from tools import paper_cost_comparison as comparison
from tools import paper_research_review as gate


def require(condition, reason):
    gate.require(condition, reason)


def paired_suite(
    binary,
    output,
    policy_path,
    policy_sha256,
    *,
    extended=False,
    study_runner=None,
):
    """Freeze both profiles before any download; never overwrite partial evidence."""
    require(type(extended) is bool, "invalid_pair_profile")
    binary = Path(binary).resolve(strict=True)
    require(binary.is_file() and os.access(binary, os.X_OK), "invalid_research_binary")
    output = Path(output)
    output = output.parent.resolve(strict=True) / output.name
    require(not os.path.lexists(output), "research_output_exists")
    policy = gate.validate_policy(gate.read_pinned(policy_path, policy_sha256))
    require(
        policy["symbol"] == study.SYMBOL and policy["interval"] == study.INTERVAL,
        "study_policy_market_mismatch",
    )
    binary_sha = research.executable_digest(binary)
    starts = study.EXTENDED_STARTS if extended else study.STUDY_STARTS
    development_days = study.EXTENDED_DEVELOPMENT_DAYS if extended else study.DEVELOPMENT_DAYS
    holdout_days = study.EXTENDED_HOLDOUT_DAYS if extended else 1
    profiles = {}
    for name, stress in (("baseline", False), ("doubled_cost", True)):
        template = study.research_template(stress)
        profiles[name] = {
            "template_sha256": history.sha256(archive.canonical(template).encode("ascii")),
            "fee_bps": template["execution"]["fee_bps"],
            "slippage_bps": template["execution"]["slippage_bps"],
        }
    plan = {
        "version": 1,
        "mode": "paired_public_paper_cost_plan",
        "live_orders_enabled": False,
        "safe_to_submit": False,
        "binary_sha256": binary_sha,
        "policy_file_sha256": policy_sha256,
        "policy": policy,
        "extended_holdout": extended,
        "profiles": profiles,
        "windows": [
            {
                "development_start": start.isoformat(),
                "development_days": development_days,
                "holdout_date": (start + timedelta(days=development_days)).isoformat(),
                "holdout_days": holdout_days,
            }
            for start in starts
        ],
    }
    output.mkdir(mode=0o700)
    plan_path = output / "pair-plan.json"
    plan_sha = study.publish(plan_path, plan)
    print(f"Frozen paired plan SHA-256: {plan_sha}", flush=True)
    retained = {}
    digests = {}
    for name, folder, stress in (
        ("baseline", "baseline", False),
        ("doubled_cost", "stress", True),
    ):
        require(research.executable_digest(binary) == binary_sha, "research_binary_changed")
        require(gate.read_pinned(policy_path, policy_sha256) == policy, "research_policy_changed")
        require(gate.read_pinned(plan_path, plan_sha) == plan, "paired_plan_changed")
        directory = output / folder
        result = research.suite(
            binary,
            directory,
            policy_path,
            policy_sha256,
            extended=extended,
            cost_stress=stress,
            study_runner=study_runner,
        )
        path = directory / "suite-summary.json"
        digest = history.sha256(history.read_regular(path, gate.MAX_FILE))
        saved = comparison.read_retained_suite(path, digest, name)
        require(saved == result, "paired_suite_receipt_mismatch")
        require(
            saved["binary_sha256"] == binary_sha
            and saved["policy_file_sha256"] == policy_sha256
            and saved["review"]["policy"] == policy
            and all(saved[field] == value for field, value in profiles[name].items()),
            "paired_suite_assumptions_changed",
        )
        require(len(saved["windows"]) == len(plan["windows"]), "paired_window_count")
        for actual, expected in zip(saved["windows"], plan["windows"]):
            require(
                all(
                    actual.get(field, 1 if field == "holdout_days" else None) == value
                    for field, value in expected.items()
                ),
                "paired_window_changed",
            )
        retained[name] = saved
        digests[name] = digest

    # Recheck the first suite after the second finishes, not just its old memory copy.
    require(research.executable_digest(binary) == binary_sha, "research_binary_changed")
    require(gate.read_pinned(policy_path, policy_sha256) == policy, "research_policy_changed")
    require(gate.read_pinned(plan_path, plan_sha) == plan, "paired_plan_changed")
    for name, folder in (("baseline", "baseline"), ("doubled_cost", "stress")):
        path = output / folder / "suite-summary.json"
        require(
            comparison.read_retained_suite(path, digests[name], name) == retained[name],
            "paired_suite_changed",
        )
    result = comparison.compare(retained["baseline"], retained["doubled_cost"])
    result.update(
        {
            "pair_plan_sha256": plan_sha,
            "baseline_sha256": digests["baseline"],
            "stress_sha256": digests["doubled_cost"],
            "retained_plan_and_window_files_verified": True,
            "both_profiles_completed": True,
            "binary_sha256": binary_sha,
            "policy_file_sha256": policy_sha256,
        }
    )
    study.publish(output / "pair-summary.json", result)
    history.sync_directory(output)
    history.sync_directory(output.parent)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-public-download", action="store_true", required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--expected-policy-sha256", required=True)
    parser.add_argument("--extended-holdout", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = paired_suite(
            args.binary,
            args.output,
            args.policy,
            args.expected_policy_sha256,
            extended=args.extended_holdout,
        )
        print(archive.canonical(report))
        # A blocked research decision is a valid completed scientific result.
        return 2 if report["decision"] == "blocked" else 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError):
        print(
            "Paired study refused; preserve partial evidence. No strategy approved.",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
