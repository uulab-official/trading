# Frozen final holdout research

An ordinary walk-forward is useful for development, but repeatedly tuning
against its out-of-sample folds makes those folds part of development.
Reserve a distinct, untouched final period before inspecting its outcomes.

## Freeze using development-only data

Export an archive research envelope that ends BEFORE the reserved period.
Choose a fixed candidate set, execution/cost/risk assumptions and the final
selection/training and holdout lengths before inspecting that period.
The last training window includes prior warmup and must fit the ordinary
240-bar replay bound; the holdout including prior warmup has the same bound.
The complete development+holdout range must fit 8,192 bars.

```sh
trading-server paper-holdout-plan --input /private/development.json \
  --train-bars 160 --holdout-bars 40 --min-train-fills 2 \
  --max-train-drawdown-bps 1000 > /private/holdout-plan.json
shasum -a 256 /private/holdout-plan.json
```

The numbers are examples, not recommended trading parameters. Retain the
exact plan file digest independently before accessing holdout data.
The plan binds every development bar and every scenario field, declared
source identity, final training results, deterministic selected strategy,
and exact UTC holdout boundaries. The candidate ranking reuses the ordinary
walk-forward training rule: eligible non-halted candidates by exact equity,
lower drawdown and lexical ID. If no candidate qualifies, no score is fabricated.

## Score exactly the reserved period

Export the same start, same template and same source identity, with EXACTLY
the reserved bars appended. Do not change parameters, candidate list,
capital, fees or historical bar values.

```sh
trading-server paper-holdout-evaluate --input /private/full.json \
  --plan /private/holdout-plan.json --expected-plan-sha256 TRUSTED_PLAN_FILE_SHA256
```

The CLI validates the external file digest first, then independently
recomputes the entire pinned development prefix and plan. Different,
shortened, extra or altered development/holdout data is refused where
it violates the pinned boundary or input rules. Only the previously selected
candidate is replayed on the exact reserved interval using fresh capital and
prior indicator warmup; no training positions or delayed orders cross the
boundary. Output binds the canonical parsed plan, complete scored data,
source/range digests and report. The canonical plan hash in the report is
distinct from the raw plan-file SHA-256 used to open it.

This is a technical separation, not a guarantee that the operator did
not previously view or repeatedly rescore the holdout. Later archive
manifests can legitimately have different outer heads; the actual
development scenario is verified by exact original fingerprint, but
the supplied archive provenance is not independently authenticated by
Rust. No performance metric triggers deployment or real capital release.
Actual market data, historically correct rules and independent research
review are still needed.

Tests: cargo test --locked --test paper_holdout_test. Synthetic inputs only.
