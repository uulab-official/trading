# One-command foreground paper pilot

This is the local **paper-only** operating entry point for the Binance
public archive, incremental strategy engine, daily verified backups and
14-day sampled health evidence. It does not install a daemon or enable
any broker or live order path. It uses the existing strategies and
operator-supplied immutable template, never chooses real-money settings.

## Optional offline workspace preparation

For a new session, the workspace helper can prepare a private directory
and empty market archive without collecting prices or launching any worker.
Supply a reviewed empty-bars scenario template, its independently retained
SHA-256, a verified executable and its independently retained SHA-256,
an explicit aligned start, a storage backend and existing private,
disjoint retention directories.

```sh
python tools/binance_paper_workspace.py \
  --destination /private/new-paper-session \
  --template /private/reviewed-template.json \
  --expected-template-sha256 TEMPLATE_SHA256 \
  --binary apps/server/target/release/trading-server \
  --expected-binary-sha256 BINARY_SHA256 \
  --backup-dir /separate-backups/paper \
  --checkpoint-dir /separate-anchors/paper \
  --start-open-ms START_UTC_MS --storage partitioned
```

The helper preserves the exact template bytes, creates an empty SQLite
archive and accounts directory, checks warmup and conservative logical
14-day capacity, and publishes `PREPARED.json` exclusively after local
preflight succeeds. It prints an argument vector for read-only preflight,
not a launch command. It does not choose a strategy or a trading amount,
validate Rust economic behavior, measure physical storage headroom,
establish independent retention failure domains, or authorize collection.
Existing or partial destinations are never overwritten, repaired or deleted.
Before manual initialization, independently recheck the retained template
and executable digests and rerun preflight with an operator-reviewed storage
policy. The prepared manifest is a point-in-time preparation record, not
an enforced runtime lock or approval to start.

### Independent verification before initialization

Retain the SHA-256 of the exact `PREPARED.json` bytes outside the workspace
at preparation time. Before initialization, stop any process using the
directory and run the independent local verifier:

```sh
python tools/binance_paper_workspace_verify.py \
  --workspace /private/new-paper-session \
  --expected-manifest-sha256 RETAINED_MANIFEST_SHA256
```

The verifier refuses altered manifests, changed template or binary digests,
unexpected arguments, relocated paths, non-private files and directories,
nonempty accounts, runtime state or receipts, and an archive with non-genesis
history. It validates the prepared identity and recalculates the logical
capacity for the current time. It opens the empty database with immutable
read-only SQLite, refusing nonempty WAL and other runtime artifacts rather
than writing or repairing them. Empty WAL/SHM sidecars from preparation may
remain. Filesystem identity is checked before and after review.

This is a point-in-time check on a trusted, quiescent local filesystem, not
an atomic snapshot or acquired owner locks. The archive's logical genesis
is verified, not an independently pinned database-file hash. Cargo may
produce a legitimately hardlinked external executable. Preparation and
verification therefore pin its bounded bytes and compare file identity
before and after reading, rather than demanding a single hardlink.
Mutable workspace files and the manifest still require a single link.
Any change to the executable through another link invalidates its digest;
these checks remain point-in-time observations, not protection against
later executable replacement. A successful
result neither establishes physical capacity nor authorizes market collection,
launches a worker, selects an investment strategy, or approves trading.

The existing synthetic Rust recovery lab now exercises the same
preparation and independent verification functions against its actual
locked Rust executable in both storage modes, before starting its
disposable synthetic pilot. After simulated state is written, the lab
requires the pristine verifier to refuse the used workspace while
preserving the original preparation receipt. These are fixture-only
acceptance checks, not an actual operator-host pilot or authorization.

### Check physical storage headroom during independent review

The pristine verifier also accepts an optional pair of independently
pinned storage-policy arguments:

```sh
python tools/binance_paper_workspace_verify.py \
  --workspace /private/new-paper-session \
  --expected-manifest-sha256 RETAINED_MANIFEST_SHA256 \
  --storage-policy /private/reviewed-storage-policy.json \
  --storage-policy-sha256 RETAINED_POLICY_SHA256
```

Use the existing storage-budget schema, with operator-selected floors for
all seven roles. The policy must be outside the workspace, retention
directories and executable. Supplying only one argument, a symlink or
an incorrect digest is refused. The verifier measures current free bytes
and inodes on the relevant filesystems, aggregating roles sharing a
device, and checks the policy and device identities again. Insufficient
headroom is reported in JSON with exit status 2, not silently accepted.
Without the pair, physical headroom remains unverified.

A passing measurement is local and point-in-time. It does not reserve
capacity, prove independent physical failure domains, predict growth,
establish 14-day operation, or authorize startup. Temporary directory
resolution may perform Python's short-lived writability probe; no
workspace state is created or repaired. Retain the verification output
separately if needed and repeat the existing locked runtime checks before
any deliberate paper collection. The synthetic recovery lab exercises
this measurement on Linux and macOS using tiny fixture-only floors;
these floors are not recommendations for a real operator host.

## Prepare on the operator host

Use a validated repository revision and locked release executable.
Python 3.10–3.12 and a trusted Unix local filesystem are required.
Use a private directory outside Git, an empty account directory for
new accounts, a reviewed template with empty bars, and two existing
disjoint backup/checkpoint directories (ideally different devices).
Choose an explicit UTC start aligned to the configured timeframe, with
enough prior closed bars for warmup. Do not silently reset an existing
session or copy a live SQLite file. The start, symbol and interval below
are placeholders, not investment advice.

```sh
cargo build --release --locked --manifest-path apps/server/Cargo.toml

python tools/binance_public_archive.py init /private/paper/archive.sqlite \
  --symbol YOUR_SYMBOL --interval YOUR_INTERVAL --start-ms START_UTC_MS
```

Before collecting any market data, run the following foreground command
with `--preflight` instead of `--allow-public-collection`. It checks the
explicit startup mode, paths (including orphaned SQLite sidecars), STOP
markers, archive integrity, logical capacity and retained evidence chain
on a resumed session. It creates no new session, worker, evidence or
backup and performs no public request. Exit zero only means configuration
checks passed; it does not reserve owner locks, establish network access,
measure free disk space or authorize trading. The real run repeats the
shared startup checks under both owner locks.

Then use a single foreground command with the same explicit settings:

```sh
python tools/binance_paper_pilot.py --allow-public-collection \
  --archive /private/paper/archive.sqlite --template /private/template.json \
  --binary apps/server/target/release/trading-server \
  --session-dir /private/paper/accounts --start-open-ms START_UTC_MS \
  --partitioned --initialize \
  --evidence /private/paper/pilot.sqlite \
  --backup-dir /separate-backups/paper \
  --checkpoint-dir /separate-anchors/paper
```

This runs one bounded cycle by default. The collector and supervisor owner
locks are held together; do not run their separate writer commands at
the same time. Before a new pilot the tool checks 14-day conservative
bar/event capacity, existing archive identity and minimum warmup.
If initial capture needs more pages, rerun the explicit initialization
only while the account directory is still empty. An existing verified
session uses --begin-evidence (not --initialize) to create a new
observation journal. Never use either flag to overwrite old evidence.

After successful initialization, remove --initialize and add --loop
for a deliberately started foreground pilot (poll default 300 seconds).
Both writer locks remain held across cycles. Each cycle collects public
bars, advances only the paper ledger, publishes an immutable daily
verified recovery bundle and records sampled evidence. The observer
performs periodic independent economic audits. Every committed sample
gets a separately retained immutable checkpoint receipt. On restart and before every subsequent collection cycle the
receipt sequence, genesis and every retained sample digest must match
the replayed SQLite chain before new data collection. Malformed,
oversized, linked or inconsistent historical receipts are refused even
if the latest receipt still matches. An already-running pilot halts on
these inconsistencies without changing the retained economic report or
recreating the missing receipt. The operator also checks STOP again
after full receipt replay, before making the next public request.
The complete scan is intentionally bounded by the existing sample limit;
it adds local I/O on each cycle and requires actual host acceptance at
the intended journal size. The sampler also checks the pinned
prior head inside its SQLite write transaction before collecting a new
sample, preventing an intervening writer from silently extending the
chain. A crash between the two publications requires operator review
rather than automatic reset. Directory separation alone does not
prove off-host or independent failure-domain storage.

A halted archive, STOP, failed backup or ambiguous evidence publication
does not silently restart. Ctrl+C stops the foreground command; it does
not clear financial risk latches or STOP markers. If the 14-day sampled
window qualifies, the loop returns without launching a new process.
A gap resets the qualifying streak. Preserve the final receipt and
independently verify it using the existing soak report command. A completed
historical qualifying window is terminal for this evidence journal: startup
and LaunchAgent export refuse to append further samples, even after current
health becomes stale. The preserved historical record is still reviewable.
Future-dated last samples refuse startup as a clock regression. A failed
pre-cycle integrity check latches the supervisor halted before any market
request, and STOP detected between cycles prevents the next collection.
The operator must investigate any refusal rather than deleting or resetting
evidence.
The local dashboard can run read-only in another terminal; use the
same session settings and --partitioned.

A passing sampled window does not prove uninterrupted uptime, real
profitability or broker authentication. The pilot never submits orders,
changes the research candidate, chooses real-money capital, or claims
that a successful test authorizes production. The Docker lab exercises
this entry point using synthetic data and the actual Rust executable;
no real 14-day duration is simulated as an operational success.

For a manually started macOS LaunchAgent after successful foreground
initialization, see [BINANCE_PAPER_LAUNCHD.md](BINANCE_PAPER_LAUNCHD.md).
No job is automatically installed or restarted.

## Bounded real public-data acceptance smoke

The separate public-paper smoke workflow runs a locked release executable
on an isolated temporary partitioned account directory using the existing
illustrative research template and approximately 48 current closed hourly
BTCUSDT bars. It checks the provider clock, performs one actual public
collection and paper cycle, independently audits the first health sample
and its retained anchor, verifies the backup and restores it to a stopped
candidate. It uploads only the derived receipt and deletes the temporary
simulation files. It does not create an operator's long-running session,
access a broker key, or establish actual uptime or profitability. A failed
or unhealthy sample returns nonzero; no synthetic substitution or hidden
retry. Ordinary CI remains network-isolated.


## One-shot operator health review

Use `tools/binance_paper_operational_check.py` with the same session,
evidence, backup and checkpoint paths as the pilot. The optional
`--expected-head` is the independently retained current evidence digest.
It must match the current local evidence head if supplied.

This command does not start a worker or collect prices. It checks the
existing paper operator observation, independently replays the pilot
evidence chain against its local receipts, binds the last sample to
the exact observed paper report and account checkpoints, and verifies
the bytes of that report's UTC-day backup against the local receipt.
It checks the backup's public archive prefix and repeats the receipt
and paper-state observations before reporting current health. Backup
bundle and receipt reads are bound to regular, single-link file descriptors
with bounded byte counts and before/after file identity checks. Before
reporting current health, the review checks that both members still have
the observed identities; a detected substitution is refused at the
backup_recheck phase. This does not provide an atomic snapshot or protect
against subsequent mutation. Backup byte integrity is not an economic
replay of the ZIP; use the separate backup verification command for that.

Exit 0 denotes a matching recent paper observation without a risk latch.
Exit 2 indicates operator attention is required (including risk-blocked,
stale, halted, historical completion or integrity-refused observations).
The JSON reports the failing review phase, local receipt validation,
whether an independently supplied head matched, and backup digest status.
No order permission or verified continuous uptime is reported. Results
are non-atomic local observations; a concurrent writer may make them
stale and a race may cause a conservative refusal. Never use the check
as a trigger to clear STOP, alter evidence or automatically retry.

### Include physical storage in current health review

Optionally supply both `--storage-policy PATH` and
`--storage-policy-sha256 DIGEST` to the one-shot operator health review.
Use the same independently retained storage-budget file as the paper
pilot. It must not overlap the session, backup/checkpoint directories
or reserved inputs. The review measures the existing seven role floors,
groups shared filesystems, and checks the policy and storage directory
identities again before its final freshness and STOP checks.

The JSON field `storage_policy_status` distinguishes `not_requested`,
`unverified`, `sufficient` and `insufficient`. If the paper evidence
and backup match but the measured capacity is insufficient, the result
is `storage_headroom_insufficient`, exit 2, with operator attention
required. The separate `paper_status` and verified observation fields
remain visible. A refused policy or observed identity change does not
produce a current success. Without the optional pair, storage headroom
is not measured by this command.

Capacity is observed only at the measurement time; it is neither reserved
nor a forecast. The later identity recheck does not remeasure free blocks.
The result does not certify separate physical failure domains or the
operator's actual 14-day capacity. No locks, worker launches, market
requests or changes to STOP are introduced. The bounded public-data
smoke exercises this check with fixture-only floors, not recommended
production sizing.

Full-chain scans and backup hashing are bounded but may be expensive
on a large session. This is an explicit one-shot check, not an HTTP
health endpoint or a scheduler. Retain the current head independently;
a local receipt is not an external witness. The regression uses synthetic
paper observations, a local SQLite archive and opaque mock backup bytes.


The expanded public smoke also captures and independently verifies a
portable historical evidence archive, then checks current operational
health against the same original evidence head and actual backup digest.
The summary explicitly identifies these successful checks and the
historical manifest digest. A missing, stale or mismatched observation
refuses the smoke; a consistent risk block remains a risk block, not
permission to trade. All temporary session and archive files are deleted
at the end of the smoke. The recorded digest is a test receipt, not a
retained operator recovery bundle or proof of continuous operation.


## Optional pinned storage budget

The foreground pilot accepts `--storage-policy PATH --storage-policy-sha256 DIGEST`
together in either preflight or collection mode. These are local operator-selected
minimum free-space and free-inode floors; there is no automatic estimate of
14-day disk usage. The JSON has version 1, mode `paper_storage_budget`, and a
roles object containing exactly market_archive, paper_accounts, supervisor_state,
pilot_evidence, backups, checkpoints and scratch. Every role has positive
integer free_mib (MiB) and free_inodes. Select and review the values for the
host's actual expected growth, backup retention and operating reserve before
use, including logs and other writers; do not copy arbitrary budgets from
another host. Retain the SHA-256 of the exact file bytes independently.
A supplied file with unknown fields, duplicate keys, missing roles, links or
a mismatching digest is refused. A preflight without this optional policy
reports storage_headroom=null and makes no physical-capacity claim.

The check uses filesystem-available blocks and inodes, not total capacity.
Role floors on the same st_dev are added together and compared against the
smallest measured availability on that device. It includes the supervisor
state directory and Python temporary staging location. Different device IDs
do not demonstrate independent hardware or available capacity in a shared
storage pool. The check refuses unknown inode capacity and read-only or
unwritable directories. Individually mounted state files are not supported.
Nested mounts, quotas, log growth, external retention and shared pools
require separate operator review. The reported budget is a momentary check,
not a space reservation.

With a supplied policy, a foreground run repeats the check under both
existing owner locks before every public request/ledger cycle, before backup
and before evidence initialization or sampling. Insufficiency refuses that
stage. The prior ledger and receipts are not erased. The operator attempts
to persist a halted supervisor state; an actual filesystem write failure
may prevent even the halt record from being written. Never interpret an
old heartbeat after a disk failure as healthy. Resolve capacity and review
retained records before restarting. A policy is loaded and pinned for the
invocation; it is not automatically reloaded, changed or bypassed.
The optional guard is also supported by the LaunchAgent exporter. Supply
the same policy path and independently retained SHA-256 explicitly. The
exporter checks the current capacity and retains the absolute policy path
and exact digest in the foreground process arguments. The worker repeats
the policy loading and filesystem checks when manually started. No
LaunchAgent is installed or started by the exporter.

The bounded public-data acceptance smoke exercises actual filesystem
measurements and guarded writes with small synthetic test floors. Those
floors are not a long-duration capacity recommendation or proof of the
operator host's capacity.

The regression suite exercises shared-device aggregation, inode exhaustion,
invalid policy and unsafe file refusal, and the foreground refusal before
public collection or before backup. Actual host capacity, storage durability
and the full elapsed pilot still require operator verification.
