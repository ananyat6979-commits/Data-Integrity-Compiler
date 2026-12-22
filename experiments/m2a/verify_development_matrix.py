"""Verify the sealed development batches and rerun comparisons from their evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from dic.pipeline import load_contract, sha256, validate_report
from experiments.m2a.compare_development_detectors import compare_development_journal
from experiments.m2a.compare_development_diagnosis import compare_development_diagnosis
from experiments.m2a.development_ledger import read_records
from experiments.m2a.diagnosis_methods import STAGES
from experiments.m2a.run_development_case import development_plan


BATCH_SIZE = 9
PAYLOADS = {"development.jsonl", "detections.json", "diagnoses.json"}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _case_keys(rows: list[dict]) -> list[list]:
    return [[row["case"], row["severity"], row["seed"]] for row in rows]


def _check_replay(record: dict) -> None:
    attempts = record["attempts"]
    stages = [attempt["stage"] for attempt in attempts]
    if len(stages) != len(set(stages)) or not set(stages) <= set(STAGES):
        raise ValueError("Replay repeats a stage or names an unknown stage")
    matches = []
    for attempt in attempts:
        residual = attempt["residual"]
        if (
            not residual or any(value is not None and (type(value) is not int or value < 0)
                                for value in residual.values())
            or attempt["elapsed_seconds"] < 0
            or attempt["execution_status"] not in {"completed", "failed"}
            or attempt["intervention"] not in {"replace_input", "replace_transformation"}
        ):
            raise ValueError("Replay attempt has invalid measurements")
        matched = all(value == 0 for value in residual.values())
        if attempt["complete_oracle_match"] is not matched:
            raise ValueError("Replay match disagrees with its recorded oracle residual")
        if matched:
            if attempt["execution_status"] != "completed":
                raise ValueError("A failed replay cannot claim a complete oracle match")
            matches.append(attempt["stage"])
    if matches:
        if matches != [stages[-1]] or record["status"] != "resolved" or record["top_stage"] != matches[0]:
            raise ValueError("Replay must stop at the first complete match")
    elif record["status"] not in {"unresolved", "unavailable"} or record["top_stage"] is not None:
        raise ValueError("Replay claims resolution without a complete oracle match")
    if record.get("reason") in {"original_attempt_not_retained", "compact_journal_has_no_replay_checkpoints"}:
        raise ValueError("Replay lacked its retained execution evidence")


def verify_matrix(repository: Path, evidence: Path, commit: str) -> dict:
    contract, _, contract_hash = load_contract(repository, version="v2")
    catalog_path = repository / "experiments/m2a/catalog/fault_catalog_v2.json"
    catalog = catalog_path.read_bytes().replace(b"\r\n", b"\n")
    # Git archives can apply the checkout's line ending conversion. Validate
    # both serializations of the same catalog and require one across the run.
    catalog_hashes = {
        hashlib.sha256(content).hexdigest()
        for content in (catalog, catalog.replace(b"\n", b"\r\n"))
    }
    plan = development_plan(json.loads(catalog))
    if len(plan) != 36:
        raise ValueError("The development design must contain all 36 cases")
    audit = _read_json(repository / contract["source_audit"]["path"])
    source = next(row for row in audit["months"] if row["month"] == "2024-01")
    context = None
    verified_replays = 0
    for offset in range(0, len(plan), BATCH_SIZE):
        batch = evidence / f"batch-{offset:02d}"
        manifest = _read_json(batch / "manifest.json")
        expected = _case_keys(plan[offset:offset + BATCH_SIZE])
        if (
            manifest["development_batch_version"] != 1 or manifest["offset"] != offset
            or manifest["case_count"] != len(expected) or manifest["case_keys"] != expected
            or manifest["source_revision"]["commit_sha"] != commit or set(manifest["files"]) != PAYLOADS
        ):
            raise ValueError(f"Batch manifest disagrees with the plan or revision for offset {offset}")
        for name, digest in manifest["files"].items():
            if sha256(batch / name) != digest:
                raise ValueError(f"Invalid {name} checksum for offset {offset}")

        journal = batch / "development.jsonl"
        records = read_records(journal)
        if _case_keys([record["identity"] for record in records]) != expected:
            raise ValueError(f"The journal does not contain the expected cases for offset {offset}")
        for record in records:
            identity = record["identity"]
            if (
                record["version"] != 2 or identity["split"] != "development"
                or identity["source"] != {"name": "yellow_tripdata_2024-01.parquet", "sha256": source["sha256"]}
                or identity["contract_sha256"] != contract_hash or identity["catalog_sha256"] not in catalog_hashes
            ):
                raise ValueError(f"Unexpected development case inputs for offset {offset}")
            current = (
                manifest["source_revision"], identity["catalog_sha256"], identity["lookup_sha256"],
                identity["code"], identity["runtime"],
            )
            if context is not None and context != current:
                raise ValueError("Development batches used different source, lookup, code, or runtime")
            context = current
            for path, contents in record["witness"].items():
                if path.endswith("/report.json"):
                    validate_report(json.loads(contents))

        detections = _read_json(batch / "detections.json")
        if detections != {"development_comparison": compare_development_journal(journal)}:
            raise ValueError(f"Detector decisions differ from the compact evidence for offset {offset}")
        diagnoses = _read_json(batch / "diagnoses.json")
        reproduced = compare_development_diagnosis(journal)
        for actual, expected_row in zip(diagnoses["development_diagnosis"], reproduced["development_diagnosis"],
                                        strict=True):
            if actual["diagnoses"] is not None:
                _check_replay(actual["diagnoses"].pop("counterfactual_replay"))
                verified_replays += 1
            if expected_row["diagnoses"] is not None:
                expected_row["diagnoses"].pop("counterfactual_replay")
        if diagnoses != reproduced:
            raise ValueError(f"Diagnosis baselines differ from the compact evidence for offset {offset}")

    return {"verification": "valid_development_matrix_witnesses", "verified_cases": len(plan),
            "verified_replay_records": verified_replays, "replay_reexecuted": False, "commit": commit}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--commit", required=True, help="Full source commit recorded by the Kaggle notebook")
    args = parser.parse_args()
    print(json.dumps(verify_matrix(args.repository.resolve(), args.evidence.resolve(), args.commit), indent=2))


if __name__ == "__main__":
    main()
