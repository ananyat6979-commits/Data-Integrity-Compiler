"""Replay one development intervention through the production v2 worker."""

from __future__ import annotations

import json
from pathlib import Path

import polars as pl

from dic.pipeline import load_contract, run, sha256
from experiments.m2a.diagnosis_methods import ReplayMeasurement
from experiments.m2a.oracles import reference_assess, reference_daily_zone_metrics, reference_join
from experiments.m2a.run_development_case import _prepare_execution
from experiments.m2a.verify_v2_run import STAGE_COLUMNS, _compare, verify_v2_run


def stage_residuals(reference_run: Path, candidate_run: Path,
                    tables: tuple[str, ...] = tuple(STAGE_COLUMNS)) -> dict[str, int]:
    residual = {}
    for table in tables:
        expected = pl.read_parquet(reference_run / f"{table}.parquet")
        actual = pl.read_parquet(candidate_run / f"{table}.parquet")
        comparison = _compare(expected, actual, STAGE_COLUMNS[table])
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


def _verify_transformation_inputs(source: Path, lookup: Path, reference_root: Path,
                                  reference_run: Path, observed_run: Path) -> dict:
    observed = json.loads((observed_run / "report.json").read_text(encoding="utf-8"))
    if (sha256(source) != observed["source_artifacts"]["trips_sha256"]
            or sha256(lookup) != observed["source_artifacts"]["lookup_sha256"]):
        raise ValueError("Transformation replay must preserve the observed inputs")
    reference = verify_v2_run(reference_root, reference_run, source, lookup)
    if reference["publication_decision"] != "published":
        raise ValueError("The trusted reference did not publish")
    return observed


def replay_cleaning(repository: Path, workspace: Path, *, source: Path, lookup: Path,
                    reference_root: Path, reference_run: Path, observed_run: Path) -> ReplayMeasurement:
    """Replace the row assessment and replay the production join and aggregation."""
    observed = _verify_transformation_inputs(source, lookup, reference_root, reference_run, observed_run)
    contract, schema, contract_hash = load_contract(repository, version="v2")
    if contract_hash != observed["contract_hash"]:
        raise ValueError("Cleaning replay requires the observed contract")

    raw = pl.read_parquet(source)
    canonical = {name.casefold(): name for name in schema["columns"]}
    aliases = contract["normalization"]["column_aliases"]
    normalized = {name: aliases.get(name) or canonical[name.casefold()] for name in raw.columns}
    raw = raw.rename({name: target for name, target in normalized.items() if name != target})
    assessment, _ = reference_assess(
        raw.with_row_index("source_row_ordinal"), contract["cleaning"]["rules"],
        observed["source_month"], contract["date_coverage"],
    )
    execution = _prepare_execution(repository, workspace)
    checkpoint = execution / "reference_assessment.parquet"
    assessment.select("source_row_ordinal", "first_failed_rule").write_parquet(checkpoint)
    trial = run(source, lookup, execution, contract_version="v2", _reference_assessment=checkpoint)
    trial_dir = execution / "data/runs" / trial["run_id"]
    residual = {
        "would_publish": int(trial["publication"]["decision"] != "published"),
        "input_digest_mismatch": sum(
            trial["source_artifacts"][artifact] != observed["source_artifacts"][artifact]
            for artifact in ("trips_sha256", "lookup_sha256")
        ),
        **stage_residuals(reference_run, trial_dir),
    }
    return ReplayMeasurement(residual=residual, peak_memory=trial["peak_memory"])


def replay_aggregation(repository: Path, workspace: Path, *, source: Path, lookup: Path,
                       reference_root: Path, reference_run: Path, observed_run: Path) -> ReplayMeasurement:
    """Replace the terminal aggregate using the observed pre-aggregation checkpoint."""
    observed = _verify_transformation_inputs(source, lookup, reference_root, reference_run, observed_run)
    checkpoint = pl.read_parquet(observed_run / "diagnostic_join.parquet")
    replacement = reference_daily_zone_metrics(checkpoint.filter(pl.col("matched_key").is_not_null()))
    execution = _prepare_execution(repository, workspace)
    table = execution / "reference_aggregate.parquet"
    replacement.write_parquet(table)
    trial = run(source, lookup, execution, contract_version="v2", _reference_aggregate=table)
    trial_dir = execution / "data/runs" / trial["run_id"]
    upstream = ("clean_trips", "diagnostic_join", "trip_enriched")
    residual = {
        "would_publish": int(trial["publication"]["decision"] != "published"),
        "input_digest_mismatch": sum(
            trial["source_artifacts"][artifact] != observed["source_artifacts"][artifact]
            for artifact in ("trips_sha256", "lookup_sha256")
        ),
        "upstream_checkpoint_changes": sum(stage_residuals(observed_run, trial_dir, upstream).values()),
        **stage_residuals(reference_run, trial_dir),
    }
    return ReplayMeasurement(residual=residual, peak_memory=trial["peak_memory"])


def replay_join(repository: Path, workspace: Path, *, source: Path, lookup: Path,
                reference_root: Path, reference_run: Path, observed_run: Path) -> ReplayMeasurement:
    """Replace lookup matches on observed clean rows and run the production downstream stages."""
    observed = _verify_transformation_inputs(source, lookup, reference_root, reference_run, observed_run)
    contract, _, contract_hash = load_contract(repository, version="v2")
    if contract_hash != observed["contract_hash"]:
        raise ValueError("Join replay requires the observed contract")
    clean = pl.read_parquet(observed_run / "clean_trips.parquet")
    lookup_key = contract["join"]["lookup_key"]
    lookup_rows = pl.read_csv(lookup, infer_schema=False).select(
        pl.col(lookup_key).str.strip_chars().cast(pl.Int64, strict=False).alias("lookup_zone"),
        pl.col(lookup_key).str.strip_chars().cast(pl.Int64, strict=False).alias("matched_key"),
        pl.col("Zone").alias("zone_name"),
    )
    matches = reference_join(clean.with_columns(pl.col("pickup_zone").cast(pl.Int64)), lookup_rows,
                             "pickup_zone", "lookup_zone", "many_to_many")
    execution = _prepare_execution(repository, workspace)
    checkpoint = execution / "reference_join.parquet"
    matches.select("source_row_ordinal", "matched_key", "zone_name").write_parquet(checkpoint)
    trial = run(source, lookup, execution, contract_version="v2", _reference_join=checkpoint)
    trial_dir = execution / "data/runs" / trial["run_id"]
    residual = {
        "would_publish": int(trial["publication"]["decision"] != "published"),
        "input_digest_mismatch": sum(
            trial["source_artifacts"][artifact] != observed["source_artifacts"][artifact]
            for artifact in ("trips_sha256", "lookup_sha256")
        ),
        "upstream_checkpoint_changes": stage_residuals(observed_run, trial_dir, ("clean_trips",))["clean_trips"],
        **stage_residuals(reference_run, trial_dir),
    }
    return ReplayMeasurement(residual=residual, peak_memory=trial["peak_memory"])
