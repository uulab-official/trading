# macOS supervised paper pilot

This is an optional local LaunchAgent export for an existing initialized
paper-only pilot. It uses no brokerage credentials, paid server, or cloud
worker. The exporter does not install, start, restart or stop a job.

First complete the foreground initialization in
[BINANCE_PAPER_PILOT.md](BINANCE_PAPER_PILOT.md), verify the retained
sample and backup, and stop any other writer. Use the exact verified
repository revision, executable and session settings. On the Mac, create
a dedicated owner-only log directory outside the accounts, backups,
checkpoints and other input locations.

```sh
mkdir -m 700 /private/paper-logs

python tools/binance_paper_launchd.py \
  --archive /private/paper/archive.sqlite --template /private/template.json \
  --binary apps/server/target/release/trading-server \
  --session-dir /private/paper/accounts --start-open-ms START_UTC_MS \
  --partitioned --evidence /private/paper/pilot.sqlite \
  --backup-dir /separate-backups/paper \
  --checkpoint-dir /separate-anchors/paper \
  --log-dir /private/paper-logs --output /private/paper-pilot.plist
```

Replace every example path and timestamp with actual operator-approved
values. The generated plist is private, exclusive and contains an
absolute argument vector, not a shell command. It only resumes an
existing pilot with retained evidence; it never includes initialization
or evidence-reset flags. Existing log paths, a STOP marker, a halted
state or invalid evidence are refused. Validation is sampled and does
not acquire owner locks; the running pilot repeats its own locked checks.

Review the exported file and exact revision before manually registering
it. The following commands are for the local logged-in macOS user,
not for CI or a remote server:

```sh
plutil -lint /private/paper-pilot.plist
LABEL=$(/usr/libexec/PlistBuddy -c 'Print :Label' /private/paper-pilot.plist)
launchctl bootstrap "gui/$(id -u)" /private/paper-pilot.plist
launchctl kickstart "gui/$(id -u)/$LABEL"
launchctl print "gui/$(id -u)/$LABEL"
```

RunAtLoad and KeepAlive are deliberately false. Do not use kickstart -k
to interrupt an existing process. There is no auto-restart after a
failure, a halt, completion, or reboot. The same owner locks and
evidence checks apply when manually restarted. Retain and inspect the
private stdout/stderr logs, dashboard and daily verified backups;
monitor disk capacity and keep independent off-device copies. The
host must remain awake, with network and clock synchronization, for
a qualifying sampled window. Do not bypass a halt to force uptime.

For an intentional emergency stop, create the existing session STOP
marker (`/private/paper/accounts.forward.STOP` in this example) and
observe that the process has stopped at a safe cycle boundary. After
it exits, unload it with `launchctl bootout "gui/$(id -u)/$LABEL"`.
If it cannot exit normally, preserve the files, stop the process
and perform the existing recovery review before any restart. Never
delete evidence, remove STOP automatically or reset paper balances.

A successful export or launch is not proof of 14 real days, actual
profitability, verified broker execution or permission to trade.
The exporter is portable Python; launchctl behavior requires an actual
macOS operator-host validation and is not exercised in Linux CI.

The exporter refuses a completed historical pilot or a future-dated retained
sample. Use the existing soak report to review completed evidence instead
of restarting its collection. A STOP marker detected between cycles prevents
the next public request; this does not imply instant interruption of an
already in-flight request.


## Optional storage headroom checks

To preserve the same explicit storage budget across manual starts, pass
`--storage-policy /private/storage-policy.json --storage-policy-sha256 DIGEST`
to the exporter. Use the policy contract described in
[BINANCE_PAPER_PILOT.md](BINANCE_PAPER_PILOT.md). Both arguments are required
together. The exporter refuses an invalid or insufficient budget and
includes the absolute path and exact digest in the generated argument
vector. On manual launch the pilot independently reloads the pinned policy
and measures its own runtime filesystem capacity, including its temporary
staging directory. The exporter cannot establish the future launch
environment's capacity. Log growth and other processes still require
separate operator monitoring. Without the optional flags no physical
storage policy is enforced. RunAtLoad and KeepAlive remain false.


## Native macOS compatibility check

Run `python tools/offline_checks.py --paper-host` from the repository root
with Python 3.11. The focused suite uses standard-library modules, real
local SQLite/filesystem operations and synthetic market observations,
with socket connections and DNS disabled in Python. It covers the paper
archive, supervisor, operations review, evidence retention, recovery,
storage policy and manual-start plist generation. It also checks the
native filesystem's free block and inode reporting without creating
files in the probed directory.

The normal CI now runs this suite on a hosted macOS runner. Release
creation and image publication depend on that job as well as the existing
Linux, lint and Docker checks. The macOS check does not install a
LaunchAgent, run launchctl, authenticate to an exchange or start an
operator's real session. Its result does not establish compatibility
with every filesystem or Mac configuration, or 14 real days of operation.


## Native Rust acceptance before publication

The separate `macos-rust-paper` job requires the same explicit Rust toolchain
version as the Docker builder (1.99.0) and the committed Cargo.lock. It
runs native ownership and IPC tests, builds a native debug executable,
then exercises the synthetic recovery lab with both SQLite and partitioned
paper storage. The lab uses only temporary fixture accounts and an injected
synthetic market feed. The build can download locked dependencies; the lab
is not an operating-system network sandbox on macOS. Linux Docker keeps
its existing network-isolated recovery checks and release-mode build.

Image publication and tag releases depend on both macOS jobs. This
provides a stronger compatibility gate than Python-only tests; it is
not evidence of a real 14-day pilot, an optimized native release binary,
launchctl registration, exchange authentication or profitability.
