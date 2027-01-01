"""Build the tables for many months, on this computer and in Snowflake.

python analytics/history.py build                  reads data/raw with DuckDB
python analytics/history.py load 2023-01 2026-09   copies the files of these months into Snowflake
python analytics/history.py build snowflake        runs the same models there
python analytics/history.py compare                are all tables the same in both?
python analytics/history.py cost                   what each step read in Snowflake, and how long it took

The Snowflake steps run in .github/workflows/snowflake.yml. DIC_STEP names a step for the last one.
`identity` shows who GitHub says is running and tries to sign in. `months` lists the months between two.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import urllib.request
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parent
TABLES = ("rides_by_day", "file_checks", "rides_by_month", "charge_comparison")
COPY = """
    copy into raw.taxi_rides from @raw.files
    file_format = (type = parquet use_logical_type = true)
    match_by_column_name = case_insensitive include_metadata = (file_name = metadata$filename)
"""
COST = """
    select query_tag, count(*) as queries, round(sum(execution_time) / 1000, 1) as seconds,
        round(sum(bytes_scanned) / 1e9, 2) as gigabytes_read
    from table(information_schema.query_history_by_warehouse(
        warehouse_name => 'TAXI', end_time_range_start => dateadd('hour', -6, current_timestamp()),
        result_limit => 10000))
    where query_tag <> '' group by query_tag order by min(start_time)
"""


def github_token() -> str:
    """GitHub vouches for the workflow for a few minutes, so no password is stored anywhere."""
    request = urllib.request.Request(
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=snowflakecomputing.com",
        headers={"Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
    with urllib.request.urlopen(request, timeout=30) as response:
        return str(json.load(response)["value"])


def identity() -> int:
    claims = github_token().split(".")[1]
    subject = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["sub"]
    print(f"GitHub says this is {subject}")
    try:
        connect().close()
    except Exception as error:
        print(f"Snowflake refused it: {error}\nThe user taxi_builder needs exactly this subject. "
              "See analytics/snowflake/account.sql.")
        return 1
    print("Snowflake let it in.")
    return 0


def connect() -> Any:
    import snowflake.connector

    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"], authenticator="WORKLOAD_IDENTITY",
        workload_identity_provider="OIDC", token=github_token(), role="TAXI_BUILDER",
        warehouse="TAXI", database="TAXI", session_parameters={"QUERY_TAG": os.environ.get("DIC_STEP", "")})


def months(first: str, last: str) -> list[str]:
    year, month = map(int, first.split("-"))
    found = []
    while f"{year}-{month:02}" <= last:
        found.append(f"{year}-{month:02}")
        year, month = (year, month + 1) if month < 12 else (year + 1, 1)
    return found


def load(connection: Any, folder: Path, wanted: Sequence[str]) -> int:
    """Copies the files as they are. Snowflake remembers a file it has loaded and skips it."""
    names = [f"yellow_tripdata_{month}.parquet" for month in wanted]
    missing = [name for name in names if not (folder / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Not in {folder}: {', '.join(missing)}. Run `dic acquire` first.")
    cursor = connection.cursor()
    for statement in (PROJECT / "snowflake" / "tables.sql").read_text(encoding="utf-8").split(";"):
        if statement.strip():
            cursor.execute(statement)
    for name in names:
        cursor.execute(f"put 'file://{(folder / name).as_posix()}' @raw.files auto_compress = false")
    cursor.execute(COPY)
    return int(cursor.execute("select count(*) from raw.taxi_rides").fetchone()[0])


def build(root: Path, target: str, arguments: Sequence[str] = ()) -> int:
    environment = {
        "DIC_HISTORY": (root / "data" / "raw").as_posix(),
        "DIC_WAREHOUSE": (root / "data" / "history.duckdb").as_posix(),
        # The models of a single month read these. They aren't built here.
        "DIC_PUBLISHED": "", "DIC_LOOKUP": "",
    }
    if target == "snowflake" and "ACTIONS_ID_TOKEN_REQUEST_URL" in os.environ:
        environment["SNOWFLAKE_TOKEN"] = github_token()
    command = [sys.executable, "-c", "from dbt.cli.main import cli; cli()", "build",
               "--select", "path:models/history", "path:tests/history", "path:seeds", *arguments,
               "--target", target, "--project-dir", str(PROJECT)]
    if "--profiles-dir" not in arguments:
        command += ["--profiles-dir", str(PROJECT)]
    return subprocess.run(command, env={**os.environ, **environment}).returncode


def rows(cursor: Any, table: str) -> list[tuple[Any, ...]]:
    """All rows in a fixed order, with one way of writing numbers and dates."""
    def plain(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return float(value) if isinstance(value, (Decimal, int, float)) else value

    found = cursor.execute(f"select * from {table}").fetchall()
    return sorted((tuple(map(plain, row)) for row in found), key=repr)


def differences(here: Any, there: Any) -> dict[str, int]:
    """How many rows differ in each table. Percentages may differ by 0.1, because one warehouse
    rounds 0.45 up and the other down."""
    def same(a: Any, b: Any) -> bool:
        return abs(a - b) < 0.11 if isinstance(a, float) and isinstance(b, float) else a == b

    found = {}
    for table in TABLES:
        first, second = rows(here, table), rows(there, table)
        found[table] = abs(len(first) - len(second)) + sum(
            not all(map(same, a, b)) for a, b in zip(first, second))
    return found


def main(arguments: Sequence[str], root: Path) -> int:
    command, *rest = arguments or ["build"]
    if command == "identity":
        return identity()
    if command == "months":
        print("\n".join(months(*rest)))
        return 0
    if command == "build":
        return build(root, rest[0] if rest else "local", rest[1:])
    if command == "load":
        print(f"{load(connect(), root / 'data' / 'raw', months(*rest)):,} rows are in Snowflake.")
        return 0
    if command == "compare":
        import duckdb

        there = connect().cursor()
        there.execute("use schema history")
        with duckdb.connect(str(root / "data" / "history.duckdb"), read_only=True) as here:
            found = differences(here, there)
        print("\n".join(f"{table}: {count} rows differ" for table, count in found.items()))
        return int(any(found.values()))
    if command == "cost":
        for row in connect().cursor().execute(COST):
            print("{}: {} queries, {} seconds, {} GB read".format(*row))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:], PROJECT.parent))
    except FileNotFoundError as error:
        sys.exit(str(error))
