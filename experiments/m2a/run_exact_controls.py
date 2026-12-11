"""Run and resume independent exact reconciliation for the M2a monthly controls."""

from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

import duckdb
import polars as pl

from dic import pipeline, worker
from dic.pipeline import load_contract, run, sha256
from experiments.m2a import development_ledger, oracles, verify_v2_run
from experiments.m2a.run_development_case import _prepare_execution


def control_months(contract: dict) -> list[str]:
    first, last = contract["evaluation"]["exact_month_range"]
    year, month = map(int, first.split("-"))
    months = []
    while (key := f"{year:04d}-{month:02d}") <= last:
        months.append(key)
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return months


def run_controls(repository: Path, workspace: Path, journal: Path, raw: Path,
                 lookup: Path, months: list[str] | None = None) -> dict:
    contract, _, contract_hash = load_contract(repository, version="v2")
    planned = control_months(contract)
    requested = planned if months is None else months
    if len(requested) != len(set(requested)) or any(month not in planned for month in requested):
        raise ValueError("Select unique months from the contract's exact-control range")

    modules = (pipeline, worker, oracles, verify_v2_run, development_ledger)
    code_hashes = {module.__name__: sha256(Path(module.__file__)) for module in modules}
    code_hashes["control_runner"] = sha256(Path(__file__))
    code_hashes["workspace_setup"] = sha256(Path(__file__).with_name("run_development_case.py"))
    schema_path = Path(pipeline.__file__).resolve().parents[2] / "schemas/report-v2.schema.json"
    code_hashes["report_schema"] = sha256(schema_path)
    common = {
        "kind": "exact_control", "contract_sha256": contract_hash,
        "lookup_sha256": sha256(lookup), "code": code_hashes,
        "runtime": {"python": platform.python_version(), "platform": platform.system(),
                    "duckdb": duckdb.__version__, "polars": pl.__version__},
    }
    results = []
    for month in requested:
        source = raw / f"yellow_tripdata_{month}.parquet"
        identity = {**common, "month": month, "source_sha256": sha256(source)}

        def execute(attempt: Path) -> dict:
            execution = _prepare_execution(repository, attempt)
            report = run(source, lookup, execution, contract_version="v2")
            run_id = report["run_id"]
            if report["publication"]["decision"] != "published":
                raise ValueError(f"Exact control {month} failed its publication checks")
            result = verify_v2_run.verify_v2_run(execution, execution / "data/runs" / run_id, source, lookup)
            return {"kind": "exact_control", "clean_run_id": run_id,
                    "current_run_id": result["current_run_id"], "verification": result}

        print(f"Reconciling exact control {month}", file=sys.stderr, flush=True)
        record = development_ledger.execute_or_resume(workspace, journal, identity, execute, compact=True)
        results.append({"month": month, **record["verification"]})
    return {"exact_controls_planned": len(planned), "exact_controls_completed_in_selection": len(results),
            "distribution_alert_controls": 0, "source_anomaly_classification": "requires_separate_review",
            "controls": results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--lookup", type=Path, required=True)
    parser.add_argument("--month", action="append", help="Run selected months in the exact-control range")
    parser.add_argument("--plan-only", action="store_true", help="Print the selected months without opening data")
    args = parser.parse_args()
    if args.plan_only:
        contract, _, _ = load_contract(args.repository, version="v2")
        planned = control_months(contract)
        selected = planned if args.month is None else args.month
        if len(selected) != len(set(selected)) or any(month not in planned for month in selected):
            parser.error("--month must select unique months in the exact-control range")
        print(json.dumps({"exact_controls_planned": len(planned), "selected_months": selected}, indent=2))
        return
    summary = run_controls(args.repository.resolve(), args.workspace.resolve(), args.journal.resolve(),
                           args.raw.resolve(), args.lookup.resolve(), args.month)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
