"""Exercise the four detection arms against verified development journal records."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from experiments.m2a.detector_methods import ARM_CHECKS, FULL_CHECKS
from experiments.m2a.development_ledger import read_records


def _report_observations(report: dict) -> dict[str, bool]:
    if report.get("contract_version") != 2 or "source_provenance" not in report:
        raise ValueError("Detector comparison requires a v2 production report")
    source = report["source_provenance"]
    # Provenance is emitted only after the physical schema and content pin pass.
    observations = {
        "source_row_count": report["row_counts"]["raw_trips"] == source["source_rows"],
        "physical_source_schema": True,
        "source_attestation": True,
    }
    for check in report["checks"]:
        name = check["id"]
        if name in FULL_CHECKS:
            if name in observations or type(check["passed"]) is not bool:
                raise ValueError("Invalid or duplicate runtime check")
            observations[name] = check["passed"]
    return observations


def _failure_observations(record: dict) -> dict[str, bool]:
    if record["error_type"] != "SourceAuditMismatch":
        return {}
    observations = {"source_attestation": False}
    facts = record.get("source_audit_observations")
    if facts is not None:
        counts = facts["expected_rows"], facts["observed_rows"]
        if (any(type(count) is not int or count < 0 for count in counts)
                or type(facts["schema_matches"]) is not bool or type(facts["content_matches"]) is not bool):
            raise ValueError("Invalid source audit observations")
        observations.update(source_row_count=counts[0] == counts[1],
                            physical_source_schema=facts["schema_matches"])
        if all(observations[key] for key in ("source_row_count", "physical_source_schema")) and facts["content_matches"]:
            raise ValueError("Source audit failure has no failed observation")
    return observations


def _decisions(observations: dict[str, bool], scratch: Path) -> dict:
    results = {}
    detector = Path(__file__).with_name("detector_methods.py").resolve()
    for arm, allowed in ARM_CHECKS.items():
        visible = {name: observed for name, observed in observations.items() if name in allowed}
        completed = subprocess.run(
            [sys.executable, str(detector), arm],
            input=json.dumps(visible), cwd=scratch, capture_output=True, text=True, check=True,
        )
        results[arm] = json.loads(completed.stdout)
    return results


def compare_development_journal(journal: Path) -> list[dict]:
    records = read_records(journal)
    if not records:
        raise ValueError("The development journal has no cases")
    result_rows = []
    with tempfile.TemporaryDirectory(prefix="dic-detector-comparison-") as folder:
        for record in records:
            identity = record["identity"]
            if record["version"] != 2 or identity.get("split") != "development":
                raise ValueError("This comparison accepts only compact development records")
            result = record["result"]
            if "observed_run_id" in result:
                run_id = result["observed_run_id"]
                report = json.loads(record["witness"][f"execution/data/runs/{run_id}/report.json"])
                observations = _report_observations(report)
            else:
                failure_id = result["failure_id"]
                failure = json.loads(record["witness"][f"execution/data/failures/{failure_id}.json"])
                observations = _failure_observations(failure)
            decisions = _decisions(observations, Path(folder))
            result_rows.append({
                "case": identity["case"], "severity": identity["severity"], "seed": identity["seed"],
                "source": identity["source"]["name"], "detectors": decisions,
            })
    return result_rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps({"development_comparison": compare_development_journal(args.journal)}, indent=2))


if __name__ == "__main__":
    main()
