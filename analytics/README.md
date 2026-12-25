# Taxi revenue models

A small [dbt](https://docs.getdbt.com) project on DuckDB. It turns the tables this repository's pipeline publishes into three tables an analyst can query: revenue by day and zone, revenue by borough for the month, and each day's trips against the usual for its weekday.

```mermaid
flowchart LR
    trips["published trip_enriched"] --> stg_trips
    zones["TLC zone table"] --> stg_zones
    stg_trips --> daily_zone_revenue
    stg_zones --> daily_zone_revenue
    daily_zone_revenue --> monthly_borough_revenue
    daily_zone_revenue --> daily_trip_comparison
    metrics["published daily_zone_metrics"] -. compared with .-> daily_zone_revenue
```

## January 2024

| Borough | Trips | Fares | Average fare | Share of fares |
|---|---:|---:|---:|---:|
| Manhattan | 2,573,728 | $38,401,571.47 | $14.92 | 72.34% |
| Queens | 257,903 | $13,612,883.87 | $52.78 | 25.64% |
| Brooklyn | 22,291 | $641,376.60 | $28.77 | 1.21% |
| Bronx | 5,758 | $190,594.30 | $33.10 | 0.36% |
| Unknown | 9,641 | $183,001.60 | $18.98 | 0.34% |
| N/A (outside the city) | 753 | $51,681.91 | $68.63 | 0.10% |
| EWR (Newark Airport) | 50 | $4,134.35 | $82.69 | 0.01% |
| Staten Island | 47 | $2,122.41 | $45.16 | 0.00% |

These are the trips the pipeline accepted from `yellow_tripdata_2024-01.parquet`, by the borough where they started. All 6,859 rows of the daily table match the pipeline's own totals. Another 17 trips in the file are dated outside January, some as far back as 2002, and are not in this table.

The [main README](../README.md#a-question-in-sql-was-it-a-good-day) shows what the third table says about January.

## Run it

First publish a month with `dic run`, as the [main README](../README.md#run-it) shows. Then, from the root of the repository:

```powershell
python -m pip install -r requirements-dbt-lock.txt
python analytics/run_dbt.py build
python analytics/run_dbt.py docs generate --static
```

The tables are written to `data/analytics.duckdb`, and the documentation to `analytics/target/static_index.html`.

`run_dbt.py` reads `data/published/CURRENT` and gives dbt the one version it selects. A run that the contract blocked is never selected, so dbt keeps reading the last good version.

## What is tested

The pipeline checks the data before it is published. dbt checks what happens afterwards.

- **The zone table again.** dbt reads the TLC file directly, and it can change after the pipeline checked it. If a zone appears twice, `unique_stg_zones_zone_id` fails, and dbt skips all marts and leaves the old ones in place. [A test](../tests/test_dbt_models.py) adds such a row and confirms this.
- **The totals.** `daily_revenue_matches_pipeline` compares trips, revenue and average fare with the pipeline's own table for every day and zone.
- **The logic.** Unit tests cover trips dated outside the file's month, the borough average, which is weighted by trips, and the comparison of days. Another test fails if a day is missing, because `lag()` would then take the wrong day as the day before.
- **The columns.** All marts have an enforced contract on column names and types.

Trips dated outside the file's month stay in the daily table, flagged, so that its totals match the pipeline. They are left out of the other two tables and reported as a warning.

## Limits

- One published run covers one month, and each build replaces the tables. There is no history across months.
- Revenue is the metered fare only. The published tables do not carry tips, tolls or surcharges.
- The checks on GitHub use a few made-up trips, not a full month.
