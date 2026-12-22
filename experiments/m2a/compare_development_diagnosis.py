"""Run diagnosis baselines on the common alerted development subset."""

from __future__ import annotations

import argparse
import json
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import duckdb
import polars as pl

from dic import pipeline, worker
from dic.pipeline import sha256
from experiments.m2a.compare_development_detectors import _failure_observations, _report_observations
from experiments.m2a.detector_methods import FULL_CHECKS
from experiments.m2a.development_ledger import _artifacts, read_records
from experiments.m2a.diagnosis_methods import BASELINES, STAGES, Intervention, compare_replays
from experiments.m2a.replay_development import replay_aggregation, replay_cleaning, replay_input, replay_join, stage_residuals
from experiments.m2a.verify_v2_run import STAGE_COLUMNS


REFERENCE_OUTPUTS = {
    "cleaning": "clean_trips",
    "join": "diagnostic_join",
    "aggregation": "daily_zone_metrics",
}


def _invoke(program: str, method: str, evidence: dict, scratch: Path) -> dict:
    executable = Path(__file__).with_name(program).resolve()
    process = subprocess.run(
        [sys.executable, str(executable), method], cwd=scratch, input=json.dumps(evidence),
        text=True, capture_output=True, check=True,
    )
    return json.loads(process.stdout)


def _reference_observations(clean: dict, observed: dict | None, failure: dict | None) -> dict:
    if observed is None:
        return {"ingestion": "different"} if failure["error_type"] == "SourceAuditMismatch" else {}

    def compare(expected, actual) -> str:
        if expected is None or actual is None:
            return "unavailable"
        return "match" if actual == expected else "different"

    comparisons = {
        "ingestion": compare(clean["source_artifacts"].get("trips_sha256"),
                             observed["source_artifacts"].get("trips_sha256")),
    }
    expected = clean["logical_output_hashes"]
    actual = observed["logical_output_hashes"]
    comparisons.update({stage: compare(expected.get(output), actual.get(output))
                        for stage, output in REFERENCE_OUTPUTS.items()})
    return comparisons


def _run_report(witness: dict, run_id: str) -> dict:
    return json.loads(witness[f"execution/data/runs/{run_id}/report.json"])


def _retained_replay(record: dict, clean: dict, observed: dict | None, diagnoses: dict,
                     retained: Path, trusted_raw: Path, scratch: Path) -> dict:
    identity = record["identity"]
    if not re.fullmatch(r"[0-9a-f]{32}", record["attempt"]):
        raise ValueError("Invalid retained attempt identity")
    attempt = retained / record["attempt"]
    if not attempt.is_dir():
        return {"status": "unavailable", "top_stage": None, "attempts": [],
                "reason": "original_attempt_not_retained"}
    if any(identity["code"].get(module.__name__) != sha256(Path(module.__file__))
           for module in (pipeline, worker)):
        raise ValueError("Replay requires the original worker and pipeline code")
    runtime = {"python": platform.python_version(), "platform": platform.system(),
               "duckdb": duckdb.__version__, "polars": pl.__version__}
    if identity["runtime"] != runtime:
        raise ValueError("Replay requires the original Python, engine versions, and platform")
    if _artifacts(attempt) != record["artifacts"]:
        raise ValueError("Retained execution files differ from the journal")
    root = attempt / "execution"
    source_name = identity["source"]["name"]
    if not re.fullmatch(r"yellow_tripdata_\d{4}-\d{2}\.parquet", source_name):
        raise ValueError("Invalid trusted source name")
    trusted_source = trusted_raw / source_name
    trusted_lookup = trusted_raw / "taxi_zone_lookup.csv"
    if (sha256(trusted_source) != identity["source"]["sha256"]
            or sha256(trusted_lookup) != identity["lookup_sha256"]):
        raise ValueError("Trusted replay inputs do not match the journal")

    observed_source = root / "observed-source" / source_name
    source = observed_source if observed_source.is_file() else trusted_source
    observed_lookup = root / "observed_lookup.csv"
    lookup = observed_lookup if observed_lookup.is_file() else trusted_lookup
    source_changed = source != trusted_source and sha256(source) != identity["source"]["sha256"]
    lookup_changed = lookup != trusted_lookup and sha256(lookup) != identity["lookup_sha256"]
    ranking = list(dict.fromkeys(diagnoses["reference_assisted_divergence"]["ranking"]
                                 + diagnoses["observed_divergence"]["ranking"] + list(STAGES)))
    reference_run = root / "data/runs" / clean["run_id"]
    interventions = {}
    observed_run = root / "data/runs" / observed["run_id"] if observed else None
    measured_before = {}
    if source_changed != lookup_changed:
        stage = "ingestion" if source_changed else "join"
        interventions[stage] = Intervention("replace_input", lambda: replay_input(
            root, scratch / ("repair-" + record["attempt"]), stage=stage,
            source=source, lookup=lookup, trusted_source=trusted_source, trusted_lookup=trusted_lookup,
            reference_root=root, reference_run=reference_run,
        ))
    elif not source_changed and not lookup_changed and observed_run is not None and observed is not None:
        fingerprint = observed["logical_output_hashes"]
        trusted_fingerprint = clean["logical_output_hashes"]
        upstream = ("clean_trips", "diagnostic_join", "trip_enriched")
        if (fingerprint.get("clean_trips") != trusted_fingerprint.get("clean_trips")
                and diagnoses["observed_divergence"]["top_stage"] == "cleaning"):
            interventions["cleaning"] = Intervention("replace_transformation", lambda: replay_cleaning(
                root, scratch / ("repair-" + record["attempt"]), source=source, lookup=lookup,
                reference_root=root, reference_run=reference_run, observed_run=observed_run,
            ))
        elif (fingerprint.get("clean_trips") == trusted_fingerprint.get("clean_trips")
              and fingerprint.get("diagnostic_join") != trusted_fingerprint.get("diagnostic_join")
              and diagnoses["observed_divergence"]["top_stage"] == "join"):
            interventions["join"] = Intervention("replace_transformation", lambda: replay_join(
                root, scratch / ("repair-" + record["attempt"]), source=source, lookup=lookup,
                reference_root=root, reference_run=reference_run, observed_run=observed_run,
            ))
            measured_before["upstream_checkpoint_changes"] = 0
        elif (all(fingerprint.get(name) == trusted_fingerprint.get(name) for name in upstream)
                and fingerprint.get("daily_zone_metrics") != trusted_fingerprint.get("daily_zone_metrics")):
            interventions["aggregation"] = Intervention("replace_transformation", lambda: replay_aggregation(
                root, scratch / ("repair-" + record["attempt"]), source=source, lookup=lookup,
                reference_root=root, reference_run=reference_run, observed_run=observed_run,
            ))
            measured_before["upstream_checkpoint_changes"] = 0
    if not interventions:
        return {"status": "unavailable", "top_stage": None, "attempts": [],
                "reason": "no_available_single_stage_replacement"}
    pre_replay = {
        "input_digest_mismatch": int(source_changed) + int(lookup_changed),
        "would_publish": int(observed is None or observed["publication"]["decision"] != "published"),
        **(stage_residuals(reference_run, observed_run) if observed_run else dict.fromkeys(STAGE_COLUMNS)),
        **measured_before,
    }
    return compare_replays(ranking, interventions, pre_replay)


def compare_development_diagnosis(journal: Path, *, retained: Path | None = None,
                                  trusted_raw: Path | None = None, scratch_dir: Path | None = None) -> dict:
    if (retained is None) != (trusted_raw is None):
        raise ValueError("Provide both retained attempts and trusted raw data for input replay")
    records = read_records(journal)
    if not records:
        raise ValueError("The development journal has no cases")
    rows = []
    for record in records:
        with tempfile.TemporaryDirectory(prefix="dic-diagnosis-comparison-", dir=scratch_dir) as folder:
            scratch = Path(folder)
            identity = record["identity"]
            if record["version"] != 2 or identity.get("split") != "development":
                raise ValueError("Diagnosis accepts only compact development records")
            result, witness = record["result"], record["witness"]
            clean = _run_report(witness, result["clean_run_id"])
            observed = failure = None
            if "observed_run_id" in result:
                observed = _run_report(witness, result["observed_run_id"])
                runtime = _report_observations(observed)
            else:
                failure = json.loads(witness[f'execution/data/failures/{result["failure_id"]}.json'])
                runtime = _failure_observations(failure)
            alert = _invoke("detector_methods.py", "full_system",
                            {key: value for key, value in runtime.items() if key in FULL_CHECKS}, scratch)
            diagnoses = None
            if alert["decision"] == "alert":
                inputs = ({}, runtime, _reference_observations(clean, observed, failure))
                diagnoses = {method: _invoke("diagnosis_methods.py", method, evidence, scratch)
                             for method, evidence in zip(BASELINES, inputs, strict=True)}
                diagnoses["counterfactual_replay"] = _retained_replay(
                    record, clean, observed, diagnoses, retained, trusted_raw, scratch
                ) if retained is not None and trusted_raw is not None else {
                    "status": "unavailable", "top_stage": None, "attempts": [],
                    "reason": "compact_journal_has_no_replay_checkpoints",
                }
            rows.append({"case": identity["case"], "severity": identity["severity"], "seed": identity["seed"],
                         "full_detection": alert, "diagnoses": diagnoses})
    return {"total_cases": len(rows), "alerted_cases": sum(row["diagnoses"] is not None for row in rows),
            "development_diagnosis": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--retained-attempts", type=Path, help="Root of the original execution attempts")
    parser.add_argument("--trusted-raw", type=Path, help="Directory with the independently trusted inputs")
    parser.add_argument("--scratch-dir", type=Path, help="Existing directory for temporary replay files")
    args = parser.parse_args()
    result = compare_development_diagnosis(args.journal, retained=args.retained_attempts,
                                           trusted_raw=args.trusted_raw, scratch_dir=args.scratch_dir)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
