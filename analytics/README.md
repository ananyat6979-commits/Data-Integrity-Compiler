# Taxi revenue models

A small [dbt](https://docs.getdbt.com) project on DuckDB. It turns the tables this repository's pipeline publishes into two tables an analyst can query: revenue by day and zone, and revenue by borough for the month.

```mermaid
flowchart LR
    trips["published trip_enriched"] --> stg_trips
    zones["TLC zone table"] --> stg_zones
    stg_trips --> daily_zone_revenue
    stg_zones --> daily_zone_revenue
    daily_zone_revenue --> monthly_borough_revenue
    metrics["published daily_zone_metrics"] -. compared with .-> daily_zone_revenue
```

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

- **The zone table again.** dbt reads the TLC file directly, and it can change after the pipeline checked it. If a zone appears twice, `unique_stg_zones_zone_id` fails, and dbt skips both marts and leaves the old ones in place. [A test](../tests/test_dbt_models.py) adds such a row and confirms this.
- **The totals.** `daily_revenue_matches_pipeline` compares trips, revenue and average fare with the pipeline's own table for every day and zone.
- **The logic.** Unit tests cover trips dated outside the file's month, and the borough average, which is weighted by trips.
- **The columns.** Both marts have an enforced contract on column names and types.

Trips dated outside the file's month stay in the daily table, flagged, so that its totals match the pipeline. They are left out of the monthly table and reported as a warning.

## Limits

- One published run covers one month, and each build replaces the tables. There is no history across months.
- Revenue is the metered fare only. The published tables do not carry tips, tolls or surcharges.
- The checks on GitHub use a few made-up trips, not a full month.
