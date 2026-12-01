# Reviewed whole-session v1 to partitioned migration

The partitioned backend is now integrated, but storage migration is
never automatic. This command creates a **new stopped paper candidate**.
It does not deploy, start a service, release real capital or alter the
source account. It requires a trusted local Unix filesystem, an exclusive
owner lock, the original source supervisor status stopped/halted, and a
preexisting source supervisor STOP marker. Retain the original data and
a full verified backup before migration. The source remains stopped.

Use the exact original session arguments and independently retained
canonical report digest (e.g. the report_sha256 from a verified recovery
bundle receipt). Do not use a digest derived from an unreviewed copy
as the sole trust anchor.

```sh
python tools/binance_paper_recovery.py migrate-partitioned \
  --archive /private/old/archive.sqlite --template /private/old/template.json \
  --binary /private/trading-server --session-dir /private/old/accounts \
  --start-open-ms ORIGINAL_START_UTC_MS \
  --expected-report-sha256 TRUSTED_ORIGINAL_REPORT_DIGEST \
  --destination /private/partition-candidate
```

Do not supply --partitioned for the original v1 source. The utility
verifies the source historical report and original archive prefix by
read-only Rust replay **before** creating a new destination. It copies
the public archive via native SQLite backup, pins the original template,
and migrates each exact account checkpoint via the Rust paper-partition
CLI. It checks every target catalog, complete economic replay and
source state again before publishing REVIEW.json. Only backend capacity
fields change: strategy IDs, economic results, pending signals, exact
event hashes and session identity must match. The public archive snapshot
can contain later bars than the last report; the migrated journal still
ends at the exact report prefix.

The candidate contains the original report (source-report.json), migrated
report (report.json), independent archive snapshot, all partitioned accounts,
halted status and both STOP markers. REVIEW.json is written only after
successful independent verification. Any failure after directory creation
leaves an isolated partial candidate; never promote or rerun in place.
No existing destination or source is overwritten.

Keep the receipt and its migrated report_sha256 independently. After
reviewing the source/candidate and ensuring the original remains stopped,
remove the candidate's two STOP markers deliberately, then use the
existing review-resume command with the candidate paths, --partitioned
and the **migrated** report digest. The review command requires the
migration receipt. Start collection and paper supervision separately
only after operator review; the migration tool never starts either.
The owner locks are local, not distributed locks across independent
machines or copies.

Regression coverage includes refusal before creating a candidate, retained
STOP markers on migration failure, and unchanged reports/checkpoints.
The network-disabled v1 Docker recovery lab also executes actual complete
multi-account migration using the compiled Rust binary, verifies the
stopped candidate, and explicitly advances one additional synthetic bar
only after reviewed resume. This is not real-market uptime or a production
migration.
