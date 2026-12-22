from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import duckdb

How = Literal["left", "inner"]
Number = int | float | Decimal

_READERS = {
    ".csv": "read_csv",
    ".tsv": "read_csv",
    ".parquet": "read_parquet",
    ".json": "read_json",
    ".jsonl": "read_json",
    ".ndjson": "read_json",
}
_NUMBERS = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"}
_NUMBERS |= {"UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT"}
_NUMBERS |= {"FLOAT", "DOUBLE", "DECIMAL"}


class JoinCheckError(ValueError):
    """The check could not run: bad file, unknown column or incompatible key types."""


@dataclass(frozen=True)
class DuplicateKey:
    """A key found more than once on the right, and the rows it adds to the result."""

    key: tuple[Any, ...]
    right_rows: int
    left_rows: int
    added_rows: int


@dataclass(frozen=True)
class Total:
    """The sum of a left column before the join and after it."""

    column: str
    before: Number
    after: Number


@dataclass(frozen=True)
class JoinReport:
    how: How
    left_rows: int
    right_rows: int
    joined_rows: int
    left_null_keys: int
    right_null_keys: int
    unmatched_left_rows: int
    added_rows: int
    duplicate_key_count: int
    duplicate_keys: tuple[DuplicateKey, ...]
    totals: tuple[Total, ...]

    @property
    def unmatched_share(self) -> float:
        return self.unmatched_left_rows / self.left_rows if self.left_rows else 0.0

    def problems(self, *, allow_fanout: bool = False, max_unmatched: float = 0.0) -> list[str]:
        """Return the reasons to stop, or an empty list when the join is safe."""
        found: list[str] = []
        if self.added_rows and not allow_fanout:
            found.append(
                f"{self.duplicate_key_count:,} repeated right key(s) add {self.added_rows:,} row(s)"
            )
        if self.unmatched_share > max_unmatched:
            effect = "get empty columns" if self.how == "left" else "are dropped"
            found.append(
                f"{self.unmatched_left_rows:,} of {self.left_rows:,} left row(s) "
                f"have no match and {effect}"
            )
        return found


def check_join(
    left: Any,
    right: Any,
    on: str | Sequence[str | tuple[str, str]],
    *,
    how: How = "left",
    sums: Sequence[str] = (),
    keys_as_text: bool = False,
    worst: int = 5,
) -> JoinReport:
    """Work out the effect of ``left JOIN right`` without building the joined rows.

    ``left`` and ``right`` are file paths, or tables DuckDB can read, such as pandas data frames.
    ``on`` is a column name, or a list whose items are names or ``(left, right)`` pairs.
    """
    if how not in ("left", "inner"):
        raise JoinCheckError(f"how must be 'left' or 'inner', not {how!r}")
    pairs = [(k, k) if isinstance(k, str) else k for k in ([on] if isinstance(on, str) else on)]
    if not pairs:
        raise JoinCheckError("give at least one key column")
    with duckdb.connect() as con:
        try:
            return _check(con, left, right, pairs, how, sums, keys_as_text, worst)
        except duckdb.Error as error:
            raise JoinCheckError(str(error)) from error


def _check(
    con: duckdb.DuckDBPyConnection,
    left: Any,
    right: Any,
    pairs: Sequence[tuple[str, str]],
    how: How,
    sums: Sequence[str],
    keys_as_text: bool,
    worst: int,
) -> JoinReport:
    left_types = _load(con, "left_input", left)
    right_types = _load(con, "right_input", right)
    left_keys = [_column(left_types, name, "left") for name, _ in pairs]
    right_keys = [_column(right_types, name, "right") for _, name in pairs]
    measures = [_column(left_types, name, "left") for name in sums]
    if not keys_as_text:
        for l_key, r_key in zip(left_keys, right_keys):
            _require_same_kind(l_key, left_types[l_key], r_key, right_types[r_key])

    cast = "::VARCHAR" if keys_as_text else ""
    keys = [f"k{i}" for i in range(len(pairs))]
    key_list = ", ".join(keys)
    any_null = " OR ".join(f"{k} IS NULL" for k in keys)
    l_select = ", ".join(f"{_quote(c)}{cast} AS {k}" for c, k in zip(left_keys, keys))
    r_select = ", ".join(f"{_quote(c)}{cast} AS {k}" for c, k in zip(right_keys, keys))
    m_select = "".join(f", {_quote(c)} AS m{i}" for i, c in enumerate(measures))
    m_sums = "".join(f", sum(m{i})" for i in range(len(measures)))

    con.execute(
        f"CREATE TEMP TABLE r AS SELECT {key_list}, count(*) AS n "
        f"FROM (SELECT {r_select} FROM right_input) GROUP BY ALL"
    )
    right_rows, right_nulls = _row(
        con, f"SELECT coalesce(sum(n), 0), coalesce(sum(n) FILTER ({any_null}), 0) FROM r"
    )
    # One row per left row, with n = how many right rows it matches. Never the joined rows.
    con.execute(
        f"CREATE TEMP TABLE m AS SELECT l.*, coalesce(r.n, 0) AS n "
        f"FROM (SELECT {l_select}{m_select} FROM left_input) l LEFT JOIN r USING ({key_list})"
    )
    (left_nulls,) = _row(con, f"SELECT count(*) FROM m WHERE {any_null}")

    left_rows = joined = unmatched = 0
    before: list[Number] = [0] * len(measures)
    after: list[Number] = [0] * len(measures)
    for n, rows, *partial in con.execute(
        f"SELECT n, count(*){m_sums} FROM m GROUP BY n ORDER BY n"
    ).fetchall():
        copies = max(n, 1) if how == "left" else n
        left_rows += rows
        joined += rows * copies
        unmatched += rows if n == 0 else 0
        for i, value in enumerate(partial):
            if value is not None:
                before[i] += value
                after[i] += value * copies

    duplicates = "SELECT {0} FROM m WHERE n > 1".format
    duplicate_count, added = _row(
        con,
        f"SELECT count(*), coalesce(sum(added), 0) FROM ("
        f"{duplicates(f'{key_list}, sum(n - 1) AS added')} GROUP BY {key_list})",
    )
    top = con.execute(
        duplicates(f"{key_list}, n, count(*) AS c, sum(n - 1) AS added")
        + f" GROUP BY {key_list}, n ORDER BY added DESC, {key_list} LIMIT {int(worst)}"
    ).fetchall()
    return JoinReport(
        how=how,
        left_rows=left_rows,
        right_rows=int(right_rows),
        joined_rows=joined,
        left_null_keys=int(left_nulls),
        right_null_keys=int(right_nulls),
        unmatched_left_rows=unmatched,
        added_rows=int(added),
        duplicate_key_count=int(duplicate_count),
        duplicate_keys=tuple(DuplicateKey(tuple(k), n, c, int(a)) for *k, n, c, a in top),
        totals=tuple(Total(c, b, a) for c, b, a in zip(measures, before, after)),
    )


def _load(con: duckdb.DuckDBPyConnection, view: str, source: Any) -> dict[str, str]:
    if isinstance(source, (str, Path)):
        path = Path(source)
        reader = _READERS.get(path.suffix.lower())
        if reader is None:
            raise JoinCheckError(f"{path}: use one of {', '.join(_READERS)}")
        if not path.is_file():
            raise JoinCheckError(f"{path}: file not found")
        literal = str(path).replace("'", "''")
        con.execute(f"CREATE TEMP VIEW {view} AS SELECT * FROM {reader}('{literal}')")
    else:
        con.register(view, source)
    return {name: kind for name, kind, *_ in con.execute(f"DESCRIBE {view}").fetchall()}


def _column(types: dict[str, str], name: str, side: str) -> str:
    if name in types:
        return name
    for column in types:
        if column.lower() == name.lower():
            return column
    raise JoinCheckError(f"no column {name!r} on the {side}; it has {', '.join(types)}")


def _require_same_kind(l_key: str, l_type: str, r_key: str, r_type: str) -> None:
    if _kind(l_type) != _kind(r_type):
        raise JoinCheckError(
            f"{l_key} is {l_type} on the left but {r_key} is {r_type} on the right; "
            "fix the types, or compare the keys as text"
        )


def _kind(duckdb_type: str) -> str:
    name = duckdb_type.split("(")[0]
    return "NUMBER" if name in _NUMBERS else name


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _row(con: duckdb.DuckDBPyConnection, query: str) -> tuple[Any, ...]:
    row = con.execute(query).fetchone()
    assert row is not None
    return row
