"""Run dbt on the tables the pipeline last published.

Usage: python analytics/run_dbt.py build
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent


def published_folder(root: Path) -> Path:
    """The folder that data/published/CURRENT selects. Other folders there may be old or partial."""
    published = root / "data" / "published"
    current = published / "CURRENT"
    if not current.is_file():
        raise FileNotFoundError(f"Nothing is published in {published}. Run `dic run` first.")
    folder = published / str(json.loads(current.read_text(encoding="utf-8"))["run_id"])
    if not folder.is_dir():
        raise FileNotFoundError(f"CURRENT selects {folder}, which does not exist.")
    return folder


def dbt_environment(root: Path) -> dict[str, str]:
    """The variables that sources.yml and profiles.yml read."""
    return {
        "DIC_PUBLISHED": published_folder(root).as_posix(),
        "DIC_LOOKUP": (root / "data" / "raw" / "taxi_zone_lookup.csv").as_posix(),
        "DIC_WAREHOUSE": (root / "data" / "analytics.duckdb").as_posix(),
    }


def main(arguments: list[str], root: Path) -> int:
    command = [sys.executable, "-c", "from dbt.cli.main import cli; cli()", *arguments]
    folders = ["--project-dir", str(PROJECT), "--profiles-dir", str(PROJECT)]
    return subprocess.run([*command, *folders], env={**os.environ, **dbt_environment(root)}).returncode


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:] or ["build"], PROJECT.parent))
    except FileNotFoundError as error:
        sys.exit(str(error))
