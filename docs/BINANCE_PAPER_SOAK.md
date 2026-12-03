# Paper pilot: capacity planning and 14-day sampled evidence

The monitor is a separate local, read-only observer. It never fetches new
market data, starts a trading process, or writes the paper accounts. Run
the existing public collector and initialized paper supervisor first.
The new forward caps are 24,576 bars and 196,608 events/account. A 14-day
pilot at 1-minute bars may fit if enough capacity remains (20,161 additional
bars and 141,127 conservative additional events per account). Older binaries
retain their smaller reported limits and are refused when insufficient. The planner conservatively budgets
seven economic/observation/seal events for every additional bar, plus an
extra boundary bar. It refuses insufficient capacity rather than changing
a strategy, rotating an account, or resetting funds.

## Local operation

Build the Rust executable using the existing locked build instructions.
Use the exact same archive, template, binary, account directory, fixed
start and failure budget as the paper supervisor. The example below
uses operator-supplied paths; it does not choose strategy parameters.

```sh
python tools/binance_paper_soak.py plan \
  --archive /private/archive.sqlite --template /private/template.json \
  --binary /private/trading-server --session-dir /private/accounts \
  --start-open-ms SESSION_START_UTC_MS
```

If eligible, repeat with `init --evidence /private/pilot-evidence.sqlite`.
Initialization requires a current reported paper state and sufficient
capacity. It creates only the evidence database, never a paper account.
Run the same arguments with `sample --evidence ... --loop --poll-seconds 300`
in a separate local terminal. The monitor persists both healthy and
unhealthy observations; use Ctrl+C to stop it. No daemon is installed.

The observer requests a full read-only Rust audit on the first sample,
after a failure or sampling gap, and at least every 50 minutes. Other
samples use the existing dashboard's archive audit, current status and
persisted account-head check. A risk-blocked account can still be a
healthy observation pipeline; the risk-block count remains visible and
must not be interpreted as permission to buy.

SQLite stores canonical samples in a SHA-256 chain, with a pinned
session identity, executable hash and policy. Every sample/report
verifies that history. A new observation must preserve nonregressing
account/market heads; full historical economic and source-prefix
verification remains the responsibility of the existing paper auditor.
Changing executable or session settings refuses the evidence rather
than silently continuing under another build. A sampling gap exceeding
six minutes, invalid observation, or missing periodic deep audit
resets the qualifying streak. The next deep success starts a new
streak. The 40,000-sample bound is deliberate; no pruning or reset.
Use trusted local storage; full-chain scans have not been benchmarked.

```sh
# Same session arguments as plan/init/sample, plus:
python tools/binance_paper_soak.py report --evidence /private/pilot-evidence.sqlite \
  --expected-head LAST_INDEPENDENTLY_RETAINED_SHA256 \
  --archive /private/archive.sqlite --template /private/template.json \
  --binary /private/trading-server --session-dir /private/accounts \
  --start-open-ms SESSION_START_UTC_MS
```

A qualifying report requires at least 14 elapsed days of consecutive
healthy samples, no excessive gap, recent deep audit and current final
sample. The separate `historical_sampled_window_complete` field records
whether a qualifying interval was previously observed in the audited
journal. `first_qualifying_window` reports its bounds and terminal sample
number even after collection stops or a later failure resets current
health. Future-dated journal tails cannot qualify historical evidence.
This historical summary is derived during replay, not a new persisted
approval; retain the independent expected head and independently review
the clock and original observations. The current health and live-order
flags do not change. Keep the latest printed hash independently. A matching supplied
head detects rollback relative to that head; a local hash chain is not
a signature, remote witness, or authenticated proof of exchange origin.
The report permanently marks continuous uptime and real authentication
as unproven and order submission as forbidden. It measures samples,
not uninterrupted service or investment profitability. Actual market
data and the passage of 14 real days must be established separately.

Run offline regressions:
`python -m unittest discover -s apps/server/tests -p test_binance_paper_soak.py`.
The full-window regression advances a synthetic clock and is not an
actual-duration operational result.


## Interrupted evidence and completion integrity

The foreground pilot holds both local owner locks before inspecting startup.
If an initialized session's archive or evidence/receipt pair fails integrity
validation, the actual run latches its supervisor state as halted with
`pilot_startup_integrity_refused` before a public fetch or strategy cycle.
The prior successful account report, failure count and timestamp are preserved.
The read-only preflight remains nonmutating, and a normally completed
historical pilot is refused without relabeling it as corrupt. Incorrect
startup flags and missing explicit initialization still require operator
review. A failure to persist the halt is an operational error, not proof
of a healthy service.

Evidence commit and independent receipt publication cannot form one SQLite
transaction. If a process exits between them, the next real startup must
refuse the mismatch and retain both the extra database observation and the
original receipt sequence. Do not recreate a missing receipt, truncate the
database, reset the account or discard a halt to bypass this boundary.
This is deliberate fail-closed behavior; no automatic repair or promotion
is implemented. An independent review of the last valid backup and retained
records is required.

Before reporting a qualifying sampled window the foreground operator now
replays the full evidence chain against every independent receipt and checks
the resulting head and sample count. A corrupt, incomplete or unverified
receipt sequence latches a halt rather than producing a successful
completion. A qualifying historical window ends the loop even if the
full recheck takes long enough that its most recent sample is no longer
current. The current-completion flag and CLI health exit status remain
freshness-dependent; an old qualifying window is not current health.
These checks do not prove continuous uptime or profitability.

The Docker builder's existing network-disabled Rust recovery lab now also
creates a separate child process that commits a synthetic observation to the
actual SQLite evidence DB and exits abruptly before publishing its receipt.
It checks that preflight refuses without mutation and that the real pilot
restart halts before fetching market data, preserves the report and evidence,
and cannot present a healthy operator status. Both ordinary and partitioned
paper storage exercise this fixture. No production host, real elapsed
14-day pilot, actual broker authentication or order is involved.


## Portable historical evidence archive

The paper account recovery bundle and the pilot evidence database serve
different purposes. The former restores an independently audited stopped
paper-account candidate. The latter is bound to the original session
identity, including local paths and the binary digest. Moving that evidence
to a new session and changing its identity would invalidate its history.

`tools/binance_paper_evidence_archive.py capture` uses the existing
session arguments plus --evidence, --checkpoint-dir, --destination and
--expected-head. The destination must be a new separate directory.
The operator must retain the independently obtained latest evidence head.
Both existing owner locks are required; an active cooperating operator
prevents capture. Native SQLite backup includes committed WAL content.
Every original receipt, including genesis, is copied byte-for-byte, and
the copied DB and full receipt sequence are independently audited.
The source configuration and receipt chain are checked again before the
manifest is published. Partial output without MANIFEST.json is not valid.

Retain the printed manifest SHA-256 and original evidence head separately.
The following command needs neither the original executable nor the
original host or session paths:

    python tools/binance_paper_evidence_archive.py verify \
      --directory /private/archived-evidence \
      --expected-manifest-sha256 RETAINED_MANIFEST_SHA256 \
      --expected-head RETAINED_EVIDENCE_HEAD_SHA256

The verifier checks the exact archive members, bounded original receipt
sequence and byte digests, SQLite integrity, original configuration and
full sample hash chain. The preserved historical qualifying window is
recomputed, never converted into current health or trading approval.
An evidence archive is a historical review artifact, not a source of
active-session state. It neither repairs a missing receipt nor restarts
an operator, and it cannot establish genuine clock passage, continuous
uptime, actual profitability or authenticated broker origin. Keep the
account recovery bundle separately and protect both from unauthorized
access. Copying the evidence archive is not a replacement for an
independently retained manifest and head.

The network-disabled Rust recovery lab additionally verifies this archive
after a synthetic source process crashes following an unanchored SQLite
commit. Regression tests cover portable replay after the original binary
and database are removed, invalid paths, an active owner, receipt
tampering, missing/extra members and partial publication. The tool does
not need or use API credentials.


For each manifest and receipt the verifier parses and hashes exactly the
same bounded bytes through a single file descriptor, refusing symlinks,
multiple hard links, oversized files, duplicate JSON keys and observed
file changes. The archive members and receipt-byte chain are rechecked
after the independent SQLite replay; unexpected WAL/SHM/journal files
are not accepted as part of the standalone archive. These checks require
a trusted, nonconcurrently modified local archive. They are not remote
witnessing, cryptographic origin authentication or distributed locking.

## Full-volume synthetic evidence benchmark

From the repository root run:

    python tools/binance_paper_evidence_scale_lab.py

The benchmark creates a disposable SQLite fixture with 4,033 samples
(genesis plus 4,032 five-minute intervals from the first observation
to the last), eight synthetic account checkpoint identities and a
one-minute market-bar count spanning 20,208 bars including warmup.
It measures fixture preparation, full retained-receipt replay, a
real evidence append transaction with receipt publication, portable
archive creation and independent verification. A deliberately altered
old receipt must be refused. The output reports elapsed milliseconds,
standalone database and receipt-file byte counts. Temporary fixture
files are removed; only derived timing/status output is printed.

The same bounded command is included in Linux Python 3.11 and native
macOS CI with a five-minute step timeout. This catches unexpectedly
expensive verification and checks realistic evidence volume, not a
guaranteed production latency or storage requirement. Bulk fixture
seeding, artificial timestamps and synthetic account heads do not
exercise market collection, actual Rust economic replay, real 14-day
uptime, portfolio returns or operator-host capacity. The real elapsed
pilot and host acceptance are still separate required checks. Never
import synthetic evidence into an operational session.
