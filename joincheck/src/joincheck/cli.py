from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict

from joincheck.check import JoinCheckError, JoinReport, Number, check_join


def main(argv: Sequence[str] | None = None) -> int:
    """Exit 0 when the join is safe, 1 when it is not, 2 when the check could not run."""
    parser = argparse.ArgumentParser(
        prog="joincheck", description="Show what a join will do to rows and totals."
    )
    parser.add_argument("left", help="CSV, TSV, Parquet or JSON file whose rows you want to keep")
    parser.add_argument("right", help="file you are joining to it")
    parser.add_argument(
        "--on", action="append", required=True, metavar="KEY", help="key, or LEFT=RIGHT; repeatable"
    )
    parser.add_argument("--how", choices=("left", "inner"), default="left")
    parser.add_argument(
        "--sum", action="append", default=[], metavar="COLUMN", help="left column to total"
    )
    parser.add_argument(
        "--max-unmatched", type=_share, default=0.0, metavar="SHARE", help="0 to 1, default 0"
    )
    parser.add_argument("--allow-fanout", action="store_true", help="repeated right keys are fine")
    parser.add_argument("--keys-as-text", action="store_true", help="compare keys as text")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    try:
        report = check_join(
            args.left,
            args.right,
            [_pair(key) for key in args.on],
            how=args.how,
            sums=args.sum,
            keys_as_text=args.keys_as_text,
        )
    except JoinCheckError as error:
        print(f"joincheck: {error}", file=sys.stderr)
        return 2

    problems = report.problems(allow_fanout=args.allow_fanout, max_unmatched=args.max_unmatched)
    if args.json:
        print(json.dumps({**asdict(report), "problems": problems}, default=str, indent=2))
    else:
        print(_render(report, problems))
    return 1 if problems else 0


def _share(text: str) -> float:
    value = float(text)
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return value


def _pair(text: str) -> tuple[str, str]:
    left, separator, right = text.partition("=")
    return (left, right) if separator else (left, left)


def _render(report: JoinReport, problems: Sequence[str]) -> str:
    lines = [
        f"rows       {report.left_rows:,} before, {report.joined_rows:,} after ({report.how} join)",
        f"unmatched  {report.unmatched_left_rows:,} left row(s), "
        + f"{report.left_null_keys:,} with an empty key",
    ]
    lines += [
        f"total      {total.column}: {_number(total.before)} before, {_number(total.after)} after"
        for total in report.totals
    ]
    if report.duplicate_keys:
        lines.append("repeated right keys that add the most rows")
        lines += [
            f"  {', '.join(map(str, item.key))}: {item.right_rows:,} right row(s), "
            f"{item.left_rows:,} left row(s), {item.added_rows:,} added"
            for item in report.duplicate_keys
        ]
    lines += [f"STOP  {problem}" for problem in problems] or ["OK"]
    return "\n".join(lines)


def _number(value: Number) -> str:
    return f"{value:,.2f}" if isinstance(value, float) else f"{value:,}"
