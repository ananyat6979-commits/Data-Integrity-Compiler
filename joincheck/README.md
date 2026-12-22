# joincheck

Tells you what a join will do to your rows and totals before you run it.

Here New York's January 2024 taxi trips are joined to a zone table in which the JFK Airport row appears twice:

```console
$ joincheck yellow_tripdata_2024-01.parquet zones.csv --on PULocationID=LocationID --sum total_amount
rows       2,964,624 before, 3,109,864 after (left join)
unmatched  0 left row(s), 0 with an empty key
total      total_amount: 79,456,384.28 before, 90,578,312.81 after
repeated right keys that add the most rows
  132: 2 right row(s), 145,240 left row(s), 145,240 added
STOP  1 repeated right key(s) add 145,240 row(s)
```

One extra row in a 265-row table adds $11.1 million to the total. The join itself would have finished without an error.

## Install

It is not on PyPI yet. Install it from this repository:

```console
pip install "git+https://github.com/ananyat6979-commits/Data-Integrity-Compiler#subdirectory=joincheck"
```

It needs Python 3.10 or newer. DuckDB is its only dependency.

## Use it in a script or in CI

The exit code is 0 when the join is safe, 1 when it is not and 2 when the check could not run.

| Option | What it does |
| --- | --- |
| `--on id` or `--on customer_id=id` | Key column, or left and right names. Repeat it for a key of several columns. |
| `--how inner` | Checks an inner join. The default is a left join. |
| `--sum amount` | Totals a left column before and after. Repeatable. |
| `--max-unmatched 0.02` | Accepts up to 2% of left rows without a match. The default accepts none. |
| `--allow-fanout` | Accepts repeated right keys. |
| `--keys-as-text` | Compares keys as text when one side holds text and the other numbers. |
| `--json` | Prints the report as JSON. |

Files can be CSV, TSV, Parquet or JSON.

## Use it from Python

`check_join` takes file paths, pandas data frames or Arrow tables.

```python
from joincheck import check_join

report = check_join(orders, customers, on=[("customer_id", "id")], sums=["amount"])
if report.problems(max_unmatched=0.02):
    raise ValueError(report.problems())
```

## How it works

It counts how many right rows each key has, then looks that count up for every left row. The joined rows are never built, so a join that would produce 40 billion rows is still counted in moments. The tests compare the counts and totals with a real DuckDB join on 40 random pairs of tables.

## Limits

- It checks one left or inner join on equal keys. It does not read SQL.
- Only left columns can be totalled.
- It holds one small record per left row while it runs.
- If your tables already live in a dbt project, a `unique` test on the right key catches the same duplicates there. pandas has `merge(validate="many_to_one")`, which raises an error but does not say how much a total would change.

## Develop

```console
cd joincheck
pip install -e ".[dev]"
pytest
mypy src tests
ruff check .
```

Apache-2.0. It grew out of the [Data Integrity Compiler](https://github.com/ananyat6979-commits/Data-Integrity-Compiler), which runs a check like this inside a full pipeline.
