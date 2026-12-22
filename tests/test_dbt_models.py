"""Runs the dbt project in analytics/ on tables published by the real pipeline."""
from __future__ import annotations

import csv
import importlib.util
import json
import shutil
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import duckdb
import pytest

from dic.pipeline import run

ROOT = Path(__file__).parents[1]


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_dbt", ROOT / "analytics" / "run_dbt.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


@pytest.fixture
def published(sample: tuple[Path, Path, Path]) -> Path:
    trips, lookup, root = sample
    (root / "data" / "raw").mkdir(parents=True)
    shutil.copy(lookup, root / "data" / "raw" / "taxi_zone_lookup.csv")
    assert run(trips, lookup, root)["outcome"] == "passed"
    return root


def _rows(root: Path, query: str) -> list[tuple[object, ...]]:
    with duckdb.connect(str(root / "data" / "analytics.duckdb"), read_only=True) as con:
        return con.execute(query).fetchall()


def test_only_the_selected_version_is_read(published: Path) -> None:
    (published / "data" / "published" / "abandoned").mkdir()
    current = json.loads((published / "data" / "published" / "CURRENT").read_text())
    assert runner.published_folder(published).name == current["run_id"]


def test_nothing_published_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="dic run"):
        runner.published_folder(tmp_path)


def test_marts_hold_the_published_trips(published: Path) -> None:
    pytest.importorskip("dbt.cli.main")
    assert runner.main(["build"], published) == 0
    # The fixture has two trips in Manhattan (10 + 20), one in Queens (5) and one in no known zone.
    assert _rows(published, """SELECT borough, trip_count, fare_revenue_usd, revenue_share_percent
        FROM monthly_borough_revenue ORDER BY borough""") == [
        ("Manhattan", 2, Decimal("30.00"), Decimal("85.71")),
        ("Queens", 1, Decimal("5.00"), Decimal("14.29")),
    ]
    assert runner.main(["docs", "generate", "--static"], published) == 0


def test_zone_duplicated_after_publication_stops_the_marts(published: Path) -> None:
    """The pipeline cannot see this one: the zone table changes after its check has passed."""
    pytest.importorskip("dbt.cli.main")
    assert runner.main(["build"], published) == 0
    before = _rows(published, "SELECT * FROM daily_zone_revenue ORDER BY ALL")
    lookup = published / "data" / "raw" / "taxi_zone_lookup.csv"
    with lookup.open("a", newline="") as stream:
        csv.writer(stream).writerow(["1", "Manhattan", "Alpha", "Yellow"])
    assert runner.main(["build"], published) != 0
    results = json.loads((ROOT / "analytics" / "target" / "run_results.json").read_text())["results"]
    status = {result["unique_id"].split(".")[2]: result["status"] for result in results}
    assert status["unique_stg_zones_zone_id"] == "fail"
    assert status["daily_zone_revenue"] == "skipped"
    assert _rows(published, "SELECT * FROM daily_zone_revenue ORDER BY ALL") == before
