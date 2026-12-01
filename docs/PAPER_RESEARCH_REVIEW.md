# Fail-closed historical research review

The standalone review gate accepts digest-pinned fixed public-study summaries
and an explicit independently retained policy. It does not select positions,
change strategy configuration, approve a paper supervisor for production,
or enable real orders. Even a passing threshold screen only indicates a
candidate for **further independent research review**. Existing paper
experiments can continue collecting evidence on failed candidates.

```sh
python tools/paper_research_review.py --policy /private/policy.json \
  --expected-policy-sha256 TRUSTED_POLICY_DIGEST \
  --study /private/study.json --expected-study-sha256 TRUSTED_STUDY_DIGEST
```

Repeat the study/digest pairs for independently retained, nonoverlapping
development + holdout periods. The gate refuses overlapping ranges,
reused plan digests, unrecognized modes, malformed fields, unsafe flags
and untrusted files. It screens consistent modeled assumptions/candidates,
sufficient evaluated folds, positive-fold ratio, modeled mean return,
drawdown, holdout fill count, holdout return and risk halts. Missing
or unscored evidence is not converted to a successful result.

The example policy in apps/server/config is illustrative only. It was
authored after the prior public study, not preregistered investment criteria.
A CI check computes file digests from the same local workflow artifacts
for consistency; this is NOT an independent trust anchor. A real review
requires predeclared criteria, externally retained evidence, original
source and plan files, independent research/market-rule review, and
actual operational validation. Exit 0 means candidate for further review,
2 means valid blocked decision, 3 means invalid evidence. All decisions
permanently set operational_approval, live_orders_enabled, safe_to_submit
and automatic_strategy_promotion false.

## Actual prior research evidence

The regression fixture public_study_20261130.json is the exact aggregate
JSON printed by the successful historical study job:
https://github.com/uulab-official/trading/actions/runs/46404503728
(336 hourly bars, 312 development and 24 reserved). It has seven scored
folds, mean -1 basis point, one positive fold, worst sampled drawdown
25 basis points, and zero holdout fills. The example policy therefore
blocks it. This is a copy of a previously observed derived summary,
not a signed or independently authenticated original artifact. The
workflow will emit a new review report with each fresh study.
