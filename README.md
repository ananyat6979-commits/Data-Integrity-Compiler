# Data Integrity Compiler

A pipeline for New York taxi data that checks each step against a written contract. When a check fails, it publishes nothing, leaves the last good tables in place and reports what the bad data would have changed.

[The experiment](docs/EXPERIMENT.md) · [How it works](docs/DESIGN.md) · [Saved reports](results/m1) · [Pipeline code](src/dic/pipeline.py) · [SQL example](#a-question-in-sql-was-it-a-good-day) · [46 months](#46-months-instead-of-one)

## In simple words

If a guest list has one name on it twice, that guest gets counted twice. Reports have the same problem when two lists are matched, and no error appears. Data Integrity Compiler checks the lists first. If something is wrong, it stops the update and keeps the last good report.

<p>
<picture>
  <source media="(max-width: 600px)" srcset="docs/figures/taxis-small.svg">
  <img width="100%" src="docs/figures/taxis.svg" alt="A comic about New York taxis, in three pictures. An inspector finds Newark Airport twice in a list of taxi zones. Every ride from there is counted twice, which makes the total $4,134 too high, while a man with a report says the average looks normal. Then a check stops the wrong numbers at a barrier, and the last good report stays up.">
</picture>
</p>

**One copied line added $4,134 that nobody paid, and the average fare didn't move.** To test the check, I copied the line for Newark Airport in a list used with 2.87 million New York taxi trips. All 50 rides from there were counted twice. The total and the number of rides doubled together, so the average stayed the same and nothing looked wrong. The check found the copied line and blocked the update.

### How it works, step by step

It's a data pipeline, a program that turns a raw file into tables a report can use. New York publishes a file of its taxi trips for every month, and this pipeline adds up the fares by day and by zone. January 2024 has 2,964,624 trips.

1. It compares the columns in the file with the ones it expects. If one is missing, or there's a new one it doesn't know, the run stops until someone has looked. [Expected columns](contracts/tlc-yellow-v1.json)
2. It takes out the rows that break a rule, and counts them. The rules are in a small text file that anyone can read, called a data contract. A fare can't be below zero, the distance has to be above zero, and the times and the zone have to be there. In January 2024 that took out 94,436 rows. [The contract](contracts/pipeline.yaml)
3. It matches every trip with a list of 265 zones, because a trip only comes with a zone number. This step is called a join, and it's the one from the story. If a zone is on the list twice, SQL returns each of its trips twice and shows no error. [Code](src/dic/pipeline.py)
4. It checks the result. Each zone may be on the list only once, and as many trips have to come out as went in. With the copied line, 2,870,188 went in and 2,870,238 came out. [Report of that run](results/m1/data/fault_report.json)
5. It saves the new tables in a new folder. One small file tells the report which folder to read, and that file is replaced in a single step, after every check has passed. So the report shows all of the new numbers or all of the old ones, never a mix. If a check fails, the old ones stay, and a note says what went wrong. When I copied the line, it named that line, the 50 trips and the $4,134.35. [Safe publication](docs/DESIGN.md#safe-publication-and-reports)

DuckDB does the heavy work. It runs SQL inside the Python program, straight on the trip files, so there's no database server to set up. A month takes 7 to 8 seconds on a free Kaggle machine. A small [dbt project](analytics) then adds up the fares by borough from the checked tables.

Here are the same five steps with taxis.

<p>
<picture>
  <source media="(max-width: 600px)" srcset="docs/figures/taxis-path-small.svg">
  <img width="100%" src="docs/figures/taxis-path.svg" alt="The five steps of Data Integrity Compiler, drawn as New York taxis. One: the file for January 2024 arrives with 2,964,624 rows, and everything stops if a column is missing or new. Two: an inspector turns away a taxi with a fare below zero. 94,436 rows broke a rule, and each is counted. Three: a list of 265 zones turns the number on a taxi into a name, such as JFK Airport. Four: 2,870,188 rides went in, and the same number has to come out. Five: one sign turns from the old report to the new one if every check passed, and stays on the old one if not.">
</picture>
</p>

### A question in SQL: was it a good day?

Once the tables have passed the checks, they can answer questions. Here's one that a manager might ask every morning. For 3 January 2024, the table shows 79,969 taxi trips, 9.5% more than the day before. Was it a good day?

This is the whole month as a calendar, in thousands of trips a day.

| Mo | Tu | We | Th | Fr | Sa | Su |
|---:|---:|---:|---:|---:|---:|---:|
| 76 | 73 | **80** | 100 | 100 | 94 | 65 |
| 78 | 90 | 93 | 102 | 101 | 102 | 91 |
| 75 | 90 | 106 | 107 | 93 | 105 | 81 |
| 83 | 97 | 102 | 107 | 103 | 107 | 89 |
| 82 | 99 | 99 |  |  |  |  |

**It looked like a good day, but it was the worst Wednesday of the month.** Read across, 80 comes after 73, so trips went up. Read down, the other four Wednesdays all had 93 or more. Taxis follow the week: Thursdays are busy, and Sundays and Mondays are slow. That makes the day before a bad thing to compare with. On 11 of 30 days it even points the wrong way, up on a slow day or down on a good one.

This query compares every day with the day before and with the same weekday. It reads [a table](analytics/models/marts/daily_zone_revenue.sql) that has the trips of each day and taxi zone.

```sql
with days as (
    select
        pickup_date,
        dayname(pickup_date) as weekday,
        cast(sum(trip_count) as bigint) as trip_count
    from daily_zone_revenue
    where in_source_month
    group by pickup_date
),

compared as (
    select
        *,
        lag(trip_count) over (order by pickup_date) as day_before,
        avg(trip_count) over (
            partition by weekday
            rows between unbounded preceding and unbounded following
            exclude current row
        ) as usual
    from days
)

select
    pickup_date,
    weekday,
    trip_count,
    round(100.0 * trip_count / day_before - 100, 1) as vs_day_before_percent,
    round(100.0 * trip_count / usual - 100, 1) as vs_usual_percent
from compared
```

1. `days` adds up all the zones, so there's one row per day. It leaves out 17 trips with a date outside January.
2. `lag` takes the number from the row before. On the calendar, that's one step to the left.
3. `partition by weekday` looks down the column. It puts all Wednesdays in one group, all Thursdays in another, and so on, and `avg` takes the average of each group.
4. `exclude current row` leaves out the day itself. Otherwise a slow Wednesday would pull down the average it's compared with, and 3 January would look 16.9% below normal instead of 20.2%.

These are the four days where the two comparisons are furthest apart.

| January | Trips | Against the day before | Against the same weekday |
|---|---:|---:|---:|
| Wed 3 | 79,969 | +9.5% | -20.2% |
| Thu 4 | 100,173 | +25.3% | -4.9% |
| Sun 14 | 91,091 | -10.4% | +16.0% |
| Sun 28 | 89,155 | -16.9% | +12.6% |

The query is part of the [dbt project](analytics/models/marts/daily_trip_comparison.sql), with a test on nine made-up days that have a known answer. A second test fails if a day is missing, because `lag` would then compare with the wrong one. A month has only four or five of each weekday, so what counts as normal is a rough number here. With more months, I'd also take the season and holidays into account.

### 46 months instead of one

So far, this was one month. To find out how well the rules hold up, I ran every file from January 2023 to October 2026 through them. That's 166,148,041 rows, and three things turned up.

<p>
<picture>
  <source media="(max-width: 600px)" srcset="docs/figures/taxis-months-small.svg">
  <img width="100%" src="docs/figures/taxis-months.svg" alt="A comic about New York taxis, in three pictures. A rule says that a ride with a fare below zero dollars is out. Twenty taxis are parked behind it, each for 100,000 rides, and an inspector says: but these are real rides! Then she looks at the week from 18 to 24 September 2023, where Friday, Saturday and Sunday are almost empty, and asks where everybody went. Last, she stops the file of June 2026, because it has a new column called request_source. The city's list of columns says that HV0003 in it means Uber.">
</picture>
</p>

**My own rule had thrown out 2 million real rides.** In January 2024, a fare below zero was a refund, so it made sense to leave those rows out. From January to November 2025, the city's files also have 2,047,054 rides with a fare below zero that people had booked in an app. The rule took them for refunds, and every check passed.

1. I noticed it when I compared each file with the city's own [count of trips](https://www.nyc.gov/assets/tlc/downloads/csv/data_reports_monthly.csv). For 2025 the city counts 47.93 million, and my rules had left 44.72 million. The new tables count every ride that someone took, even if its fare is wrong, and come to 47.92 million. [Code](analytics/models/history/stg_rides.sql)
2. The pipeline now stops when the rules take out more than 5% of a file. In those 11 months it was 6.3% to 11.4%, and in all the others 4.6% at most. I chose the limit after I had seen these numbers, so its first real test is still to come. [Code](src/dic/pipeline.py)
3. Three days in September 2023 are almost empty. From the evening of the 21st to the 24th, about 300,000 rides are missing from the file. A test now reports every day that has less than a fifth of its usual rides. Even 23 February 2026 had 26%, when a [blizzard](https://www.claimsjournal.com/news/national/2026/02/23/335841.htm) closed the streets until noon. [Test](analytics/tests/history/no_day_is_nearly_empty.sql)
4. In June 2026, the files got a new column. The pipeline stopped at each of the five files since then, as it should, until I had read the city's [description](https://www.nyc.gov/assets/tlc/downloads/pdf/data_dictionary_trip_records_yellow.pdf) of it. The column says which app a ride came from. In October 2026, Uber passed on 751,592 rides and Lyft 485,538.

The tables are part of the same [dbt project](analytics#46-months), with 14 tests that look for surprises like these. DuckDB builds them from all 46 files in 9 seconds on a computer with four cores. A new month is added without reading the old files again.

### Did the congestion charge change taxi rides?

Since 5 January 2025, a taxi ride that touches Manhattan at or below 60th Street costs 75 cents more. The new tables show what happened to the rides.

<p>
<picture>
  <source media="(max-width: 600px)" srcset="docs/figures/taxis-apps-small.svg">
  <img width="100%" src="docs/figures/taxis-apps.svg" alt="Two years of taxi rides, one taxi for a million rides. In 2024, 36.5 million rides were priced by the meter and 4.1 million were booked in an app. In 2025, 36.3 million were priced by the meter and 11.6 million were booked in an app.">
</picture>
</p>

Taxis had 18% more rides in 2025 than in 2024. All of the growth was booked in an app, at a price fixed beforehand. App rides also grew in areas where nobody pays the charge, so they can't show what it did.

That leaves the rides priced by the meter. I compared 38 zones that have the charge with 14 zones right next to them, each day with the same date a year before. [Query](analytics/models/history/charge_comparison.sql)

| Rides on the meter, against the year before | With the charge | Next door | Difference in points |
|---|---:|---:|---:|
| 2024, before the charge | -1.8% | -0.4% | -1.4 (± 2.0) |
| 2025, its first year | -0.9% | -1.3% | +0.5 (± 2.6) |
| 2026, up to October | -10.4% | -2.3% | -8.1 (± 2.7) |

**In its first year, I can't see that the charge changed anything.** Both areas lost about 1%, and the difference between them is smaller than in 2024, when there was no charge. In 2026 the zones with the charge lost far more. The charge was still the same, so something else may have changed, and these tables can't tell what.

The comparison has weak spots. Drivers and riders can move to the zones next door. A ride that was ordered in an app but priced by the meter counts as a ride on the meter. And a [study](https://doi.org/10.1016/j.trip.2026.101908) that used forecasts instead of the zones next door did find fewer taxi trips. The numbers in the table are rounded, and ± is two standard errors.

The rest of this page goes into detail. To start it yourself, go to [Run it](#run-it).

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
- **Rejected rows.** If the rules take out more than 5% of a file, the run is blocked, because then the rule may be wrong and not the rides. The contract can set another limit.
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

## Limits

- I planted one fault, and it is exactly the kind the uniqueness check looks for. This does not show how many real faults the pipeline would catch.
- Clean runs over three different months raised no alarm. That is too few to estimate a false alarm rate.
- Over 46 months, the checks blocked six files: five because of a new column, and one because of other number types and a column name in small letters. They let 11 files through in which a rule took out real rides. The 5% limit that blocks those now was chosen after I had seen them.
- There is only one join to blame, so finding the right step was easy.
- The saved evidence leaves out the raw and output tables. You can check its totals and hashes, but recomputing the rows needs the full run.
- It assumes one writer on a local disk.

A larger experiment with more kinds of fault is [specified but not finished](docs/M2A.md).

## License

Licensed under Apache-2.0. Copyright 2026 Ananya Tiwari. NYC TLC data and the zone lookup are separate, with their own terms, and are not covered by this license.
