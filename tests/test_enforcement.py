"""Rows and runs the contract does not allow must never reach the published tables."""
import io
import json
import subprocess
import sys

import duckdb
import pytest

from dic import worker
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


def test_an_unrecognized_column_needs_a_decision_before_publication(sample):
    trips, lookup, root = sample
    rewrite_trips(trips, "SELECT *, 1 AS surprise FROM {trips}")
    blocked = run(trips, lookup, root)
    check = next(c for c in blocked["checks"] if c["id"] == "schema_policy")
    assert blocked["outcome"] == "blocked" and check["unrecognized_added_columns"] == ["surprise"]
    assert blocked["evidence"]["suspected_transformation"] is None
    assert not (root / "data/published/CURRENT").exists()
    assert run(trips, lookup, root, accept_schema_review=True)["outcome"] == "passed"


def test_contract_v2_has_no_schema_review_to_accept(sample):
    trips, lookup, root = sample
    with pytest.raises(RuntimeError, match="no review to accept"):
        run(trips, lookup, root, contract_version="v2", accept_schema_review=True)


def test_a_changed_required_type_is_blocked_even_when_review_is_accepted(sample):
    trips, lookup, root = sample
    rewrite_trips(trips, "SELECT * REPLACE ('ten' AS fare_amount) FROM {trips}")
    report = run(trips, lookup, root, accept_schema_review=True)
    assert report["outcome"] == "blocked"
    assert report["cleaning"]["rejected_rows_by_rule"]["nonnegative_fare"] == 4


def set_lookup_ids(lookup, first, second):
    lookup.write_text(lookup.read_text().replace("\n1,", f"\n{first},").replace("\n2,", f"\n{second},"))


@pytest.mark.parametrize(("ids", "outcome", "failed"), [
    ((1, 2), "passed", set()),                                      # 1 of 4 rows has no zone
    ((7, 2), "blocked", {"unmatched_share"}),                       # 3 of 4
    ((8, 9), "blocked", {"unmatched_share", "output_not_empty"}),   # all
])
def test_rows_without_a_zone_can_only_be_a_minority(sample, ids, outcome, failed):
    trips, lookup, root = sample
    set_lookup_ids(lookup, *ids)
    report = run(trips, lookup, root)
    assert report["outcome"] == outcome
    assert {c["id"] for c in report["checks"] if not c["passed"]} == failed
    assert (root / "data/published/CURRENT").exists() is (outcome == "passed")


def test_no_usable_rows_at_all_is_not_published(sample):
    trips, lookup, root = sample
    rewrite_trips(trips, "SELECT * REPLACE (-1.0::DOUBLE AS fare_amount) FROM {trips}")
    assert run(trips, lookup, root)["outcome"] == "blocked"


def test_the_command_exits_with_3_when_the_contract_blocks(sample):
    trips, lookup, root = sample
    raw = root / "data/raw"
    raw.mkdir(parents=True)
    trips.rename(raw / "yellow_tripdata_2024-01.parquet")
    lookup.rename(raw / "taxi_zone_lookup.csv")

    def dic_run():
        return subprocess.run([sys.executable, "-m", "dic.cli", "run", "--month", "2024-01"], cwd=root, capture_output=True, text=True)

    assert dic_run().returncode == 0
    set_lookup_ids(raw / "taxi_zone_lookup.csv", 8, 9)
    blocked = dic_run()
    assert blocked.returncode == 3 and json.loads(blocked.stdout)["outcome"] == "blocked"


def test_a_failed_run_leaves_other_runs_alone(tmp_path, monkeypatch):
    """Another run may create its folder at any moment, so only the failing run's own folder may go."""
    def fail(_trips, _lookup, root, *_args, run_id, **_options):
        for name in (run_id, "other"):
            (root / "data" / "runs" / name).mkdir(parents=True)
        raise RuntimeError("stopped halfway")

    request = {"trips_path": "t", "lookup_path": "l", "root": str(tmp_path)}
    monkeypatch.setattr(worker, "run_in_process", fail)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
    monkeypatch.setattr(sys, "addaudithook", lambda _hook: None)
    with pytest.raises(RuntimeError, match="stopped halfway"):
        worker.main()
    assert [p.name for p in (tmp_path / "data/runs").iterdir()] == ["other"]
