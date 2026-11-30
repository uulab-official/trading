# Verified historical Binance Spot daily files

This is separate from the current public REST archive and forward accounts.
Use only for offline archive research, never as a current quotation or broker
execution. The daily file format and checksums are documented by Binance:
https://github.com/binance/binance-public-data

## Explicit public download and cross-check

```sh
python tools/binance_history_evidence.py download-day --allow-public-download \
  --symbol BTCUSDT --interval 1h --date 2025-01-01 \
  --destination /private/history/day-2025-01-01 --cross-check-rest
```

The example is a data format test, not an investment or strategy recommendation.
Only fixed public GET URLs on data.binance.vision are allowed for the ZIP
and its CHECKSUM. No inherited proxy configuration, authentication, arbitrary
URL, redirects, or private endpoint. The ZIP SHA-256 must match the provider's
checksum; neither is a digital signature. The parser reads exactly the named
CSV, without extraction, with bounded compressed/decompressed bytes.
Only complete UTC days are accepted. Pre-2025 Spot timestamps are in
milliseconds, and dates beginning 2025-01-01 in microseconds. Exact boundary
conversion rejects wrong units, missing/reordered/duplicate bars and bad OHLCV.
No silent decimal rounding is performed. Fixed intervals dividing a UTC day
are supported; variable calendar intervals are not.

With --cross-check-rest, also verify server clock/closed-day boundary and
compare **all** normalized bars against the public REST klines endpoint in
bounded pages of at most 1,000. This is a same-provider consistency check,
not independent exchange authentication. A mismatch, rate limit or refused
download produces no successful evidence. No account mutation.

The new private directory contains the original ZIP, checksum and a receipt
with its exact digest and cross-check status. Preserve the receipt and
original bytes. A failed partial publication is not automatically promoted.
Historical Binance archives may be revised: never overwrite a reviewed
manifest or silently accept a changed ZIP hash.

## Pin an explicit research set

Copy verified ZIPs with their original names into one dedicated private
directory. Create a manifest with consecutive UTC dates and the reviewed
ZIP SHA-256 values from independently retained receipts, for example:

```json
{
  "version": 1,
  "symbol": "BTCUSDT",
  "interval": "1h",
  "days": [
    {"date": "2025-01-01", "sha256": "REPLACE_WITH_REVIEWED_ZIP_DIGEST"}
  ]
}
```

Retain the manifest's raw SHA-256 separately. Local export validates every
file (including days outside the selected range) against that exact
manifest, up to 366 days and 8,192 bars; this is an explicit finite research
bound, not a new rolling window. All inputs remain private; review the
provider's dataset terms before redistributing files.

```sh
python tools/binance_history_evidence.py research-export \
  --manifest /private/manifest.json --expected-manifest-sha256 TRUSTED_DIGEST \
  --directory /private/history --template /private/template.json \
  --start-open-ms 1735689600000 --count 24 > /private/research.json
```

Use the existing Rust paper-walk-forward --archive-input research path with
adequate warmup/train/test lengths for your pinned sample. The source label
binance-spot-daily-file-v1 is accepted for research only, not paper-forward.
The envelope binds all files and bars to deterministic source/range hashes.
The engine does not authenticate the supplied digest. Current market filters
may differ from historical ones; supply an explicit compatible static market
template. Off-grid values remain a refusal rather than being silently changed.
The data evidence must be retained independently of research performance.

Run mock-only regressions with:
`python -m unittest discover -s apps/server/tests -p test_binance_history_evidence.py`.
No live network calls are required by the ordinary CI.

## Bounded actual-data smoke workflow

The separate `Public market history evidence` GitHub Actions workflow
checks two fixed official BTCUSDT hourly days spanning the timestamp
transition, plus a separate one-day public REST comparison. It runs
on importer/workflow changes in pull requests and can be manually
dispatched. It retains only receipts, not original data. Standard
required CI stays network-isolated for runtime smoke checks and tests.
Public endpoint access may be refused by the venue or runner network.
A refusal is recorded as a failed smoke job, never a synthetic success;
do not bypass access restrictions or silently substitute mock data.
A passing result establishes only the tested sample's format/checksum
or same-provider consistency, not profitability or operational uptime.

For a fixed actual-data research trial, see [BINANCE_PUBLIC_RESEARCH_TRIAL.md](BINANCE_PUBLIC_RESEARCH_TRIAL.md).
