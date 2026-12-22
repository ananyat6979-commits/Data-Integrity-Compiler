# How the pipeline works

## Data and contracts

Acquire official TLC sources (the project does not download them implicitly):

- Yellow taxi trip files: <https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page>
- Zone lookup CSV: <https://www.nyc.gov/assets/tlc/downloads/pdf/taxi_zone_lookup.csv>

Place immutable inputs at `data/raw/yellow_tripdata_YYYY-MM.parquet` and `data/raw/taxi_zone_lookup.csv`. `dic acquire --month YYYY-MM` records retrieval date, exact monthly source URLs, SHA-256 checksums, and schema comparison in `data/source-manifest.json`. It preserves the retrieval date when the month and source checksums are unchanged. The manifest retains separate entries for each month. Raw files are ignored by Git.

`contracts/pipeline.yaml` is loaded for every run and references `tlc-yellow-v1.json`. The combined contract hash covers both files after newline normalization, so the same contract has the same identity on Windows and Unix; it is recorded in reports and manifests. The JSON defines the January 2024 source schema and required columns. The known `cbd_congestion_fee` addition in 2025 is compatible. Missing required columns are incompatible; unrecognized additions, optional-column removals, and optional type changes require review. A run whose schema is incompatible is blocked. One that needs review is blocked too, until you have looked at the change and pass `--accept-schema-review`. TLC records can include negative fares, zero or invalid distances, out-of-range timestamps, null location IDs, and evolving fee columns. No source finding is silently repaired.

## Pipeline and semantics

```text
raw_trips → clean_trips → trip_enriched → daily_zone_metrics
```

For M1, code restricts the join key to `PULocationID`, because downstream daily metrics are grouped by pickup date and pickup zone. The M1 contract cannot change the join key to a different TLC zone field without changing the pipeline's meaning; other keys are rejected explicitly. Cleaning rules use structured `id`, `column`, `operator`, and optional `value` fields. Operators are restricted to `not_null`, `parseable_timestamp`, `>=`, and `>`. Column identifiers are checked against the referenced schema, and comparison values are bound as SQL parameters. A value that is missing, not a number, or not finite fails every comparison. Rejected rows are attributed to their first failing rule, with counts per rule that reconcile to the rejected total. Record identity is `(source SHA-256, DuckDB file_row_number)` assigned during ingestion of one immutable Parquet file. Never derive identity from unordered query output.

The contract configures join cardinality (`many_to_one` or `many_to_many`), lookup uniqueness severity (`block` or `warn`), and unmatched-key handling (`exclude` or `block`). Even with `exclude`, a run is blocked when more than half of its joined rows have no zone (set `join.max_unmatched_share` to change this) or when nothing is left to publish. The diagnostic LEFT JOIN reports matched, unmatched, and multiple-match counts. Counts and row inflation are exact. Fare and revenue use DuckDB DECIMAL arithmetic; JSON encodes money as decimal strings, and stage tables are written as Parquet by DuckDB. Logical fingerprints combine an exact row count with an order-independent sum of DuckDB row hashes. They support repeatability checks with the pinned DuckDB version, not cryptographic proofs. CI also pins a canonical SHA-256 over ordered small-fixture business rows for Windows/Linux portability. If DuckDB's hash differs across operating systems, the canonical fixture hash is the cross-platform acceptance value; investigate and document the difference rather than silently changing the expected fingerprint. Source artifacts use SHA-256.

## Safe publication and reports

Each run stages all artifacts under a unique run ID, validates contracts, then atomically replaces `data/published/CURRENT` via same-filesystem rename to a complete immutable version manifest. A failed validation publishes nothing. An existing version remains selected after a failed or interrupted attempt; interruption before pointer replacement can leave only an unreferenced staging/version directory, never a partially visible table set. Consumers resolve tables only through `CURRENT`. This prototype assumes a single writer on a local filesystem with atomic same-volume rename; it does not claim multi-writer or network-filesystem guarantees.

Blocked runs retain reports and diagnostics. Errored runs write a failure record and remove their incomplete staging directory. A hard process kill can leave an orphan; `dic gc --root .` lists eligible UUID-named incomplete run or publication directories and stale pointer temporaries without deleting them. Injector evidence folders and other non-run directories are excluded. Use `--delete` only after reviewing the dry-run candidates. The collector requires the repository root, preserves complete and blocked evidence, uses a 24-hour age threshold, and rechecks publication references before removal.

Every new report is validated at runtime against `schemas/report-v2.schema.json`; the v1 schema remains available for historical reports. Peak working set is measured in the dedicated experiment process. Linux reports `ru_maxrss` converted from KiB to bytes; macOS reports its native byte value; Windows uses the process peak working set. The report includes status, method, platform, units, conversion, and process scope. If measurement is unavailable, the run continues and records the reason. Reports include per-rule cleaning rejections, contract hash, independent checks, key multiplicities, impact, runtimes, publication decision, and diagnostic limitations. Observed invariant violations are separated from inferred cause.

The M1 defect is intentionally the exact case the uniqueness and row-conservation checks are designed to catch. Two or three clean-month controls are useful smoke tests, but zero alerts there is not a meaningful false-alarm-rate estimate. The join is also a single, obvious suspected transformation; do not claim root-cause accuracy until testing faults across at least three stages. A pre-existing duplicate lookup key is a baseline contract violation, not evidence of the injected fault. Conflicting-attribute duplicates, streaming, ML impact, UI/API, and broader benchmarks are deferred.

The `m1-verified` tag records the earlier implementation, which allowed any schema-valid contract join key even though pickup-zone aggregation remained hardcoded. The current code rejects keys other than `PULocationID`; this known tag limitation does not mean the tag has been rewritten or that its historical evidence uses the revised implementation.
