# Data Integrity Compiler

A pipeline for New York taxi data that checks each step against a written contract. When a check fails, it publishes nothing, leaves the last good tables in place and reports what the bad data would have changed.

[The experiment](docs/EXPERIMENT.md) · [How it works](docs/DESIGN.md) · [Saved reports](results/m1) · [Pipeline code](src/dic/pipeline.py)

## One duplicated row

The pipeline joins each trip to a lookup table with one row per taxi zone. I copied one row in that table, the one for Newark Airport, and ran January 2024 through it. That is 2.87 million trips, and 50 of them started at Newark.

<picture>
  <source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="docs/figures/newark-small-dark.svg">
  <source media="(max-width: 600px)" srcset="docs/figures/newark-small-light.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/newark-dark.svg">
  <img src="docs/figures/newark-light.svg" alt="Newark Airport pickup revenue by day in January 2024, with the same amount added again by the duplicate row." width="100%">
</picture>

Every Newark trip matched twice. Revenue rose by $4,134.35 over 22 days. The average fare for the zone did not move, because the total and the trip count doubled together, so a check on averages would have missed it.

The contract says each zone must appear once, so the run was blocked. This is part of its [report](results/m1/data/fault_report.json):

```json
"outcome": "blocked",
"checks": [
  { "id": "lookup_non_null_unique", "passed": false, "duplicate_keys": { "1": 2 } }
],
"evidence": {
  "affected_input_rows": 50,
  "earliest_divergence": "trip_enriched",
  "suspected_transformation": "pickup_zone_lookup_join"
}
```

## What it checks

- **Source columns.** A missing required column blocks the run. An unknown new column blocks it until you have looked and passed `--accept-schema-review`.
- **Trip rows.** Rows with missing timestamps or zones, negative fares or no distance are rejected and counted by the first rule they fail. January 2024 lost 94,436 rows this way.
- **The join.** The number of rows out is compared with the number in, and the difference is traced to the duplicated keys.
- **Publishing.** Tables are written to a new version first. One file, `CURRENT`, is then switched to it in a single rename, so a failed or interrupted run never leaves half a table visible.

The published tables feed a small [dbt project](analytics) that builds revenue by day, zone and borough. It compares every daily total with the pipeline's own, and for January 2024 all 6,859 matched.

## Run it

Python 3.10 to 3.13:

```powershell
py -3.10 -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
python -m pip install -r requirements-m2a-oracle-lock.txt
python -m pip install --no-deps -e .
```

The tests use small made-up trips and need no download:

```powershell
python -m pytest
```

For the full experiment, put the [January 2024 trips](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page) at `data/raw/yellow_tripdata_2024-01.parquet` and the [zone table](https://www.nyc.gov/assets/tlc/downloads/pdf/taxi_zone_lookup.csv) at `data/raw/taxi_zone_lookup.csv`. The recorded runs used up to 3.83 GB of memory.

```powershell
dic acquire --month 2024-01
dic experiment-m1 --month 2024-01 --key 1
```

If your machine is too small, there is a [Kaggle notebook](docs/EXPERIMENT.md#run-the-full-data-validation-on-kaggle).

`dic run` exits with 0 when the data was published, 3 when the contract blocked it, 1 on an error and 2 on wrong usage, so a scheduler can stop.

## Check your own join

The pipeline only reads taxi data. [joincheck](joincheck) is a small separate tool that runs the same kind of check on any two files and shows what a join would do to your rows and totals.

## Limits

- I planted one fault, and it is exactly the kind the uniqueness check looks for. This does not show how many real faults the pipeline would catch.
- Clean runs over three different months raised no alarm. That is too few to estimate a false alarm rate.
- There is only one join to blame, so finding the right step was easy.
- The saved evidence leaves out the raw and output tables. You can check its totals and hashes, but recomputing the rows needs the full run.
- It assumes one writer on a local disk.

A larger experiment with more kinds of fault is [specified but not finished](docs/M2A.md).

## License

Licensed under Apache-2.0. Copyright 2026 Ananya Tiwari. NYC TLC data and the zone lookup are separate, with their own terms, and are not covered by this license.
