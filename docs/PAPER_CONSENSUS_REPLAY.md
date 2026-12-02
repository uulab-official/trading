# Reproducible retained consensus research evidence

The fixed consensus experiment now retains its validated public daily
ZIP bytes, original checksum files, daily receipts, derived reports
and final result. The result contains each receipt digest and links
the screen, experiment and manifests. The log emits the exact SHA-256
of result.json. Retain that digest separately from the artifact.

To replay, supply the original artifact directory and a locally trusted
executable matching the binary digest in the pinned experiment:

```sh
python tools/paper_consensus_replay.py \
  --binary apps/server/target/release/trading-server \
  --source matched-market-evidence \
  --expected-result-sha256 <independently-retained-digest>
```

The replay validates the fixed profile and manifest chronology,
checks each pinned ZIP and receipt, and runs the same experiment using
only retained source files in a new temporary directory. A holdout is
supplied only if requested by the frozen development decision, in
the original sequence. Prior REST cross-check receipts are retained,
not claimed to have been repeated. The replay requires byte-identical
final result and all recreated files, including the raw reports.
Missing, altered, linked, special or unexpected files and directories
fail closed. Inventory traversal has explicit entry, depth, individual
file and aggregate byte bounds. It checks the entire recreated path
inventory as well as file digests. This is not a race-free filesystem
snapshot; the operator must use a stable private artifact directory
and a trusted executable outside it. Matching a digest does not
establish who produced it. Keep log digests and other unrelated files
outside the bundle directory.

The matched-market public workflow performs a second, local replay
after the original research, with the same built binary. The hash
taken from the just-completed CI run checks internal reproducibility,
not independent authentication; for subsequent verification use the
separately retained original log digest. Exact reproduction across
different binaries/builds is not claimed. This is historical PAPER
research, not broker reconciliation or a profitability guarantee.

## Reserved-period regression coverage

The original real historical experiments did not qualify a candidate.
Synthetic full-run fixtures therefore exercise both otherwise unobserved
branches: a positive reserved-period result under both modeled costs and
a blocked result under stress costs. They verify that the reserved days
are requested only after both plans and the frozen screen exist, and that
all 63 retained days reproduce offline. These are test fixtures, not
positive market performance evidence.

Before replaying, validate the consistency of the retained selection,
reserved-period flag, pinned plan/report bytes, holdout thresholds and
final decision. Reject an invented reserved period or damaged plan before
executing the local research binary. Receipt pins and timestamp units
are checked explicitly. The original data and profitability criteria
are unchanged.
