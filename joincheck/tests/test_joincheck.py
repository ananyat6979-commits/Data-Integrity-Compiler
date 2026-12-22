from __future__ import annotations

import json
import random
from decimal import Decimal
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from joincheck import DuplicateKey, JoinCheckError, Total, check_join
from joincheck.cli import main

ORDERS = "order_id,customer_id,amount\n1,10,100\n2,10,50\n3,11,70\n4,12,30\n5,,20\n"
CUSTOMERS = "id,region\n10,North\n10,South\n11,East\n13,West\n13,West\n"


@pytest.fixture
def files(tmp_path: Path) -> tuple[str, str]:
    left, right = tmp_path / "orders.csv", tmp_path / "customers.csv"
    left.write_text(ORDERS)
    right.write_text(CUSTOMERS)
    return str(left), str(right)


def test_left_join_reports_fanout_unmatched_and_total(files: tuple[str, str]) -> None:
    report = check_join(*files, [("customer_id", "id")], sums=["amount"])
    assert (report.left_rows, report.right_rows, report.joined_rows) == (5, 5, 7)
    assert (report.unmatched_left_rows, report.left_null_keys, report.added_rows) == (2, 1, 2)
    # Key 13 also repeats, but no order uses it, so it adds nothing and is not reported.
    assert report.duplicate_keys == (DuplicateKey((10,), 2, 2, 2),)
    assert report.totals == (Total("amount", 270, 420),)
    assert len(report.problems()) == 2
    assert report.problems(allow_fanout=True, max_unmatched=0.4) == []


def test_inner_join_drops_unmatched_rows_from_the_total(files: tuple[str, str]) -> None:
    report = check_join(*files, [("customer_id", "id")], how="inner", sums=["amount"])
    assert report.joined_rows == 5
    assert report.totals == (Total("amount", 270, 370),)
    assert "are dropped" in report.problems()[1]


@pytest.mark.parametrize("how", ["left", "inner"])
@pytest.mark.parametrize("seed", range(20))
def test_matches_a_real_join(how: str, seed: int) -> None:
    rng = random.Random(seed)

    def keys(count: int) -> dict[str, list[object]]:
        return {
            "a": [rng.choice([None, 1, 2, 3, 4]) for _ in range(count)],
            "b": [rng.choice([None, "x", "y"]) for _ in range(count)],
        }

    left = pd.DataFrame({**keys(30), "v": [rng.randint(-5, 9) for _ in range(30)]})
    left = left.astype({"a": "Int64"})
    right = pd.DataFrame(keys(8)).astype({"a": "Int64"})
    with duckdb.connect() as con:
        con.register("l", left)
        con.register("r", right)
        expected = con.execute(
            f"SELECT count(*), coalesce(sum(l.v), 0) FROM l {how} JOIN r USING (a, b)"
        ).fetchone()
    report = check_join(left, right, ["a", "b"], how=how, sums=["v"])  # type: ignore[arg-type]
    assert (report.joined_rows, report.totals[0].after) == expected


def test_huge_fanout_is_counted_without_building_it() -> None:
    frame = pd.DataFrame({"k": [1] * 200_000})
    assert check_join(frame, frame, "k").joined_rows == 200_000**2


def test_decimal_totals_stay_exact(tmp_path: Path) -> None:
    left = tmp_path / "it's left.parquet"
    with duckdb.connect() as con:
        con.sql("SELECT 1 AS k, 0.10::DECIMAL(9,2) AS v FROM range(3)").write_parquet(str(left))
    report = check_join(left, pd.DataFrame({"k": [1, 1]}), "K", sums=["V"])
    assert report.totals == (Total("v", Decimal("0.30"), Decimal("0.60")),)


def test_text_and_number_keys_are_refused_unless_compared_as_text() -> None:
    left, right = pd.DataFrame({"k": ["1", "02"]}), pd.DataFrame({"k": [1, 2]})
    with pytest.raises(JoinCheckError, match="VARCHAR on the left"):
        check_join(left, right, "k")
    assert check_join(left, right, "k", keys_as_text=True).unmatched_left_rows == 1


def test_whole_numbers_match_numbers_with_a_decimal_point() -> None:
    # pandas turns a whole number column into floats as soon as one value is missing.
    left = pd.DataFrame({"k": [1, 2, None]})
    report = check_join(left, pd.DataFrame({"k": [1, 2]}), "k")
    assert (report.unmatched_left_rows, report.left_null_keys) == (1, 1)


def test_empty_left_table_is_safe() -> None:
    empty = pd.DataFrame({"k": pd.Series([], dtype="int64")})
    report = check_join(empty, pd.DataFrame({"k": [1]}), "k")
    assert (report.joined_rows, report.problems()) == (0, [])


def test_cli_exit_codes(files: tuple[str, str], capsys: pytest.CaptureFixture[str]) -> None:
    base = [*files, "--on", "customer_id=id", "--sum", "amount"]
    assert main(base) == 1
    assert "amount: 270 before, 420 after" in capsys.readouterr().out
    assert main([*base, "--allow-fanout", "--max-unmatched", "0.4"]) == 0
    assert capsys.readouterr().out.endswith("OK\n")
    assert main([*base, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["joined_rows"] == 7


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (["--on", "nope"], "no column 'nope' on the left"),
        (["--on", "customer_id=id", "--sum", "nope"], "no column 'nope'"),
    ],
)
def test_cli_explains_bad_columns(
    files: tuple[str, str], change: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*files, *change]) == 2
    assert message in capsys.readouterr().err


def test_missing_and_unknown_files() -> None:
    with pytest.raises(JoinCheckError, match="file not found"):
        check_join("missing.csv", "missing.csv", "k")
    with pytest.raises(JoinCheckError, match="use one of"):
        check_join("book.xlsx", "book.xlsx", "k")
