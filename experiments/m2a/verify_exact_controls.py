"""Verify compact evidence for the complete v2 exact-control month inventory."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from dic.pipeline import load_contract, validate_report
from experiments.m2a.development_ledger import read_records
from experiments.m2a.run_exact_controls import control_months
from experiments.m2a.verify_v2_run import STAGE_COLUMNS


def verify_control_journal(repository: Path, journal: Path, months: list[str] | None = None) -> dict:
    contract, _, contract_hash = load_contract(repository, version="v2")
    planned = control_months(contract)
    requested = set(planned if months is None else months)
    if not requested or not requested <= set(planned):
        raise ValueError("Requested controls are outside the contract range")
    audit = json.loads((repository / contract["source_audit"]["path"]).read_text(encoding="utf-8"))
    sources = {item["month"]: item for item in audit["months"]}

    seen = set()
    run_context = None
    for record in read_records(journal):
        identity = record["identity"]
        result = record["result"]
        month = identity.get("month")
        if record["version"] != 2 or result.get("kind") != "exact_control" or month not in requested:
            raise ValueError(f"Unexpected record in the exact-control journal for {month}")
        if month in seen:
            raise ValueError(f"Duplicate exact control for {month}")
        seen.add(month)
        context = {key: identity[key] for key in ("contract_sha256", "lookup_sha256", "code", "runtime")}
        if run_context is not None and context != run_context:
            raise ValueError("Exact controls do not share a contract, lookup, implementation, and runtime")
        run_context = context
        if identity["contract_sha256"] != contract_hash or identity["source_sha256"] != sources[month]["sha256"]:
            raise ValueError(f"Control source or contract disagrees with the pinned audit for {month}")

        run_id = result["clean_run_id"]
        report = json.loads(record["witness"][f"execution/data/runs/{run_id}/report.json"])
        validate_report(report)
        verification = result["verification"]
        if verification["source_rows"] != sources[month]["rows"]:
            raise ValueError(f"Source row count disagrees with the pinned audit for {month}")
        if report["row_counts"]["raw_trips"] != verification["source_rows"]:
            raise ValueError(f"Report and reconciled source row count differ for {month}")
        if report["row_counts"]["clean_trips"] != verification["clean_rows"]:
            raise ValueError(f"Report and reconciled clean row count differ for {month}")
        if verification["stages"].keys() != STAGE_COLUMNS.keys():
            raise ValueError(f"Exact control has an incomplete stage inventory for {month}")
        for stage, comparison in verification["stages"].items():
            expected_count = comparison["expected_rows"]
            reported_rows = report["logical_output_hashes"][stage].split(";", 1)[0]
            if expected_count != comparison["observed_rows"] or reported_rows != f"rows={expected_count}":
                raise ValueError(f"Stage row count differs for {month}/{stage}")

    if missing := sorted(requested - seen):
        raise ValueError(f"Exact-control journal is missing months: {', '.join(missing)}")
    return {"verification": "valid_exact_control_witnesses", "contract_sha256": contract_hash,
            "verified_months": sorted(seen), "full_inventory": seen == set(planned),
            "raw_files_reopened": False}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--month", action="append", help="Verify an explicitly selected subset")
    args = parser.parse_args()
    print(json.dumps(verify_control_journal(args.repository.resolve(), args.journal, args.month), indent=2))


if __name__ == "__main__":
    main()
