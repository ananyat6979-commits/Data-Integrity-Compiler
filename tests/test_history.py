"""Builds the tables for many months from made-up files, with DuckDB and with a pretend Snowflake."""
from __future__ import annotations

import importlib.util
import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest

ROOT = Path(__file__).parents[1]
# The comparison with the year before needs the same month twice, and every month in between.
MONTHS = [*(f"2030-{month:02}" for month in range(5, 13)), *(f"2031-{month:02}" for month in range(1, 6))]
NEW_COLUMNS = ", 0.75 * (pu = 161)::int as cbd_congestion_fee, case when app then 'HV0003' end as request_source"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("history", ROOT / "analytics" / "history.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


history = _load_script()


def write_file(folder: Path, month: str, skip_day: int = 0, refunds: int = 1) -> None:
    """Every day has ten rides on the meter from each zone, five app rides, and a refund from one zone."""
    name = f"yellow_tripdata_{month}.parquet"
    columns = "" if month == "2030-05" else NEW_COLUMNS  # The oldest file lacks the two newest columns.
    duckdb.sql(f"""copy (
        select '{name}' as file_name, 2 as VendorID,
            day + interval 9 hour as tpep_pickup_datetime, day + interval 10 hour as tpep_dropoff_datetime,
            pu as PULocationID, pu as DOLocationID, if(app, 0, 1)::bigint as payment_type,
            -- App rides came with a fare below zero in 2025, and they are rides all the same.
            case when app then -3.0 when n > 10 then -12.5 else 12.5 end::double as fare_amount,
            2.0::double as trip_distance {columns}
        from range(date '{month}-01', date '{month}-01' + interval 1 month, interval 1 day) days(day),
            (values (161), (237)) zones(pu), (values (true), (false)) booked(app), range(1, 11 + {refunds}) rides(n)
        where n <= case when app then 5 when pu = 161 then 10 + {refunds} else 10 end
            and (day(day) <> {skip_day} or n = 1)
    ) to '{(folder / name).as_posix()}' (format parquet)""")


@pytest.fixture
def files(tmp_path: Path) -> Path:
    folder = tmp_path / "data" / "raw"
    folder.mkdir(parents=True)
    for month in MONTHS:
        write_file(folder, month)
    return tmp_path


def failed_tests() -> set[str]:
    found = json.loads((ROOT / "analytics" / "target" / "run_results.json").read_text())["results"]
    return {result["unique_id"].split(".")[2] for result in found if result["status"] != "pass"
            and result["unique_id"].startswith("test.")}


def test_refunds_are_not_rides_and_app_rides_below_zero_are(files: Path) -> None:
    pytest.importorskip("dbt.cli.main")
    assert history.build(files, "local") == 0
    with duckdb.connect(str(files / "data" / "history.duckdb"), read_only=True) as con:
        # May has 31 days, each with 20 rides on the meter, 10 in the app and a refund.
        assert con.execute("""select file_rows, refunds, rides, refund_percent, first_rules_lost_percent,
            thinnest_day_percent, city_rides from file_checks where file_month = '2031-05-01'""").fetchone() == (
            31 * 31, 31, 31 * 30, 3.2, 35.5, 100.0, None)
        assert con.execute("""select rides, meter_rides, app_rides, rides_vs_year_before, uber_rides
            from rides_by_month where file_month = '2031-05-01'""").fetchone() == (930, 620, 310, 0.0, 310)


def test_an_empty_day_a_lost_month_and_greedy_rules_are_reported(files: Path) -> None:
    pytest.importorskip("dbt.cli.main")
    write_file(files / "data" / "raw", "2031-02", skip_day=12)
    write_file(files / "data" / "raw", "2031-03", refunds=3)
    (files / "data" / "raw" / "yellow_tripdata_2030-09.parquet").unlink()
    assert history.build(files, "local") != 0
    assert failed_tests() == {"no_day_is_nearly_empty", "rules_take_out_few_rows", "every_month_is_there"}


def test_months() -> None:
    assert history.months("2030-11", "2031-02") == ["2030-11", "2030-12", "2031-01", "2031-02"]


class PretendConnection:
    """fakesnow doesn't know INCLUDE_METADATA. The made-up files bring the column with them."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def cursor(self) -> PretendConnection:
        self.running = self.connection.cursor()
        return self

    def execute(self, statement: str) -> Any:
        return self.running.execute(re.sub(r"include_metadata = \(.*\)", "", statement))


@pytest.fixture
def pretend_snowflake(tmp_path: Path) -> Iterator[tuple[Any, Path]]:
    fakesnow = pytest.importorskip("fakesnow")
    pytest.importorskip("dbt.adapters.snowflake")
    import snowflake.connector

    with fakesnow.server() as address:
        connection = snowflake.connector.connect(**address, database="TAXI", schema="HISTORY")
        connection.cursor().execute("create database if not exists TAXI")
        connection.cursor().execute("create schema if not exists TAXI.HISTORY")
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        output = {"type": "snowflake", "threads": 2, "database": "TAXI", "schema": "HISTORY", "warehouse": "TAXI",
                  **{key: address[key] for key in ("user", "password", "account", "host", "port", "protocol")}}
        # JSON is valid YAML.
        (profiles / "profiles.yml").write_text(json.dumps({"taxi_analytics": {"outputs": {"snowflake": output}}}))
        yield connection, profiles
        connection.close()


def test_snowflake_gets_the_same_tables_when_a_month_is_added_later(
        files: Path, pretend_snowflake: tuple[Any, Path]) -> None:
    connection, profiles = pretend_snowflake
    pretend = PretendConnection(connection)
    assert history.load(pretend, files / "data" / "raw", MONTHS[:-1]) > 0
    assert history.build(files, "snowflake", ["--profiles-dir", str(profiles)]) == 0
    before = history.load(pretend, files / "data" / "raw", MONTHS[:-1])
    assert history.load(pretend, files / "data" / "raw", MONTHS[-1:]) == before + 31 * 31
    assert history.build(files, "snowflake", ["--profiles-dir", str(profiles)]) == 0

    assert history.build(files, "local") == 0
    with duckdb.connect(str(files / "data" / "history.duckdb"), read_only=True) as here:
        there = connection.cursor()
        there.execute("use schema TAXI.HISTORY")
        assert history.differences(here, there) == dict.fromkeys(history.TABLES, 0)
        assert len(history.rows(here, "charge_comparison")) == 2
