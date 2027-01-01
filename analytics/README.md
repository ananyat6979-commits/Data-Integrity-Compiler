# Taxi revenue models

A small [dbt](https://docs.getdbt.com) project on DuckDB. It turns the tables this repository's pipeline publishes into three tables an analyst can query: revenue by day and zone, revenue by borough for the month, and each day's trips against the usual for its weekday. A second part builds tables for [46 months](#46-months), in DuckDB or in Snowflake.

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

## 46 months

The models in [`models/history`](models/history) read the city's monthly files directly and don't need a run of the pipeline. The [main README](../README.md#46-months-instead-of-one) shows what came out.

```mermaid
flowchart LR
    files["one file for each month"] --> stg_rides --> rides_by_day
    rides_by_day --> file_checks
    rides_by_day --> rides_by_month
    rides_by_day --> charge_comparison
    city["the city's own count"] -. compared with .-> file_checks
    zones["38 zones with the charge, 14 next door"] --> charge_comparison
```

- `stg_rides` decides what each row is: a ride or a refund, priced by the meter or booked in an app.
- `rides_by_day` adds up the rides by day and zone. It's an incremental model, so it only reads files that are new. After the city corrects an old file, build with `--full-refresh`.
- `file_checks` asks if a file looks complete, `rides_by_month` shows how the rides developed, and `charge_comparison` asks if the congestion charge changed them.

Put the files for the months you want, such as `yellow_tripdata_2026-10.parquet`, in `data/raw`. Then, from the root of the repository:

```powershell
python analytics/history.py build
```

The tables are written to `data/history.duckdb`. The tests look for the surprises of the past four years: a month that isn't there, a file that is more than 5% away from the city's count, a day with almost no rides, and rules that take out too much. Two more compare the zones with the rides that really paid the charge, and the old rules with what the pipeline left of each file. September 2023 misses three days, so it's listed as a [known gap](macros/known_gaps.sql), and the tests still report every other month.

### In Snowflake

The same models run in Snowflake, a data warehouse in the cloud. To try it with your own copy of this repository:

1. Open a Snowflake account and run [`snowflake/account.sql`](snowflake/account.sql) in it once, with your repository's name and ids in it. It makes the smallest warehouse, a spending limit and an empty database. It also makes a user for the workflow, without a password: GitHub signs a token that says which repository is running, and Snowflake only lets in this one.
2. Save the account name that the script shows at the end as the repository variable `SNOWFLAKE_ACCOUNT`.
3. Start the [snowflake workflow](../.github/workflows/snowflake.yml). It builds all tables with DuckDB and in Snowflake, adds the last month separately, compares every row and lists how long each step took.

On 1 January 2027 it ran in a real account, on a free trial. [That run](https://github.com/ananyat6979-commits/Data-Integrity-Compiler/actions/runs/53144097474) loaded 166,148,041 rows, and no row differs between DuckDB and Snowflake in any of the four tables. A percentage may differ by 0.1, because the two round differently.

| Step | Time in Snowflake | Read |
|---|---|---|
| Load 45 months | 234.2 seconds | 2.74 GB |
| Build all tables from them, with the checks | 8.7 seconds | 4.02 GB |
| Load one more month | 27.3 seconds | 0.08 GB |
| Add it to the tables, with the checks | 4.5 seconds | 0.61 GB |

DuckDB needs 9 seconds for all 46 files, so these tables aren't too big for one computer. A shared warehouse starts to make sense when several people work with the same tables.

## Limits

- One published run covers one month, and each build replaces these three tables. The history across months is in separate models, described above.
- Revenue is the metered fare only. The published tables do not carry tips, tolls or surcharges.
- The checks on GitHub use a few made-up trips, not a full month.
