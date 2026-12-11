"""Replay one input replacement through the production v2 worker."""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl

from dic.pipeline import load_contract, run, sha256
from experiments.m2a.diagnosis_methods import ReplayMeasurement
from experiments.m2a.run_development_case import _prepare_execution
from experiments.m2a.verify_v2_run import STAGE_COLUMNS, _compare, verify_v2_run


def stage_residuals(reference_run: Path, candidate_run: Path) -> dict[str, int]:
    residual = {}
    for table, columns in STAGE_COLUMNS.items():
        expected = pl.read_parquet(reference_run / f"{table}.parquet")
        actual = pl.read_parquet(candidate_run / f"{table}.parquet")
        comparison = _compare(expected, actual, columns)
        residual[table] = comparison["missing_rows"] + comparison["unexpected_rows"]
    return residual


def replay_input(repository: Path, workspace: Path, *, stage: str,
                 source: Path, lookup: Path, trusted_source: Path, trusted_lookup: Path,
                 reference_root: Path, reference_run: Path) -> ReplayMeasurement:
    """Replace one input and compare the replay against independently verified output stages."""
    if stage not in ("ingestion", "join"):
        raise ValueError("Input replacement requires a source or lookup boundary")
    trusted = json.loads((reference_run / "report.json").read_text(encoding="utf-8"))
    _, _, contract_hash = load_contract(repository, version="v2")
    if trusted["contract_hash"] != contract_hash:
        raise ValueError("Trusted reference does not use the replay contract")
    source_matches = sha256(source) == sha256(trusted_source)
    lookup_matches = sha256(lookup) == sha256(trusted_lookup)
    if stage == "ingestion" and not source_matches and lookup_matches:
        replay_source, replay_lookup = trusted_source, lookup
    elif stage == "join" and source_matches and not lookup_matches:
        replay_source, replay_lookup = source, trusted_lookup
    else:
        raise ValueError("The requested intervention must change exactly its declared input")

    reference = verify_v2_run(reference_root, reference_run, trusted_source, trusted_lookup)
    if reference["publication_decision"] != "published":
        raise ValueError("The trusted reference did not publish")

    execution = _prepare_execution(repository, workspace)
    observed = run(replay_source, replay_lookup, execution, contract_version="v2")
    run_dir = execution / "data/runs" / observed["run_id"]
    residual = {
        "would_publish": int(observed["publication"]["decision"] != "published"),
        "input_digest_mismatch": sum(
            observed["source_artifacts"][artifact] != trusted["source_artifacts"][artifact]
            for artifact in ("trips_sha256", "lookup_sha256")
        ),
        **stage_residuals(reference_run, run_dir),
    }
    return ReplayMeasurement(residual=residual, peak_memory=observed["peak_memory"])
