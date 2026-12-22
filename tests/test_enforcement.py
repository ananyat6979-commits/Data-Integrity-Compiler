"""Rows and runs the contract does not allow must never reach the published tables."""
import json
import subprocess
import sys

import duckdb
import pytest

from dic.pipeline import run


def rewrite_trips(trips, select):
    """Replace the trips file with a query over its own rows."""
    source, target = trips.as_posix(), trips.with_suffix(".new").as_posix()
    with duckdb.connect() as con:
        con.execute(f"COPY ({select.format(trips=f'read_parquet({source!r})')}) TO {target!r} (FORMAT PARQUET)")
    trips.with_suffix(".new").replace(trips)


@pytest.mark.parametrize(("column", "value", "rule"), [
    ("fare_amount", "NULL", "nonnegative_fare"),
    ("trip_distance", "NULL", "positive_distance"),
    ("trip_distance", "'nan'::DOUBLE", "positive_distance"),
    ("trip_distance", "'inf'::DOUBLE", "positive_distance"),
])
def test_missing_and_non_finite_values_are_rejected(sample, column, value, rule):
    trips, lookup, root = sample
    rewrite_trips(trips, f"SELECT * REPLACE (CASE WHEN PULocationID = 1 THEN {value} ELSE {column} END AS {column}) FROM {{trips}}")
    report = run(trips, lookup, root)
    assert report["cleaning"]["rejected_rows_by_rule"][rule] == 2
    assert report["row_counts"]["clean_trips"] == 2
