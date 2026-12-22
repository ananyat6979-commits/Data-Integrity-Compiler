"""Rank pipeline stages and evaluate bounded, single-stage replays."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import perf_counter

from dic.worker import _deny_ground_truth


STAGES = ("ingestion", "cleaning", "join", "aggregation")
CHECK_STAGES = {
    "source_row_count": "ingestion",
    "physical_source_schema": "ingestion",
    "source_attestation": "ingestion",
    "cleaning_retention_completeness": "cleaning",
    "lookup_non_null_unique": "join",
    "reference_lookup_non_null_unique": "join",
    "left_join_row_count_conservation": "join",
    "join_cardinality": "join",
    "join_key_non_null": "join",
    "unmatched_lookup_keys": "join",
    "declared_join_key_matches": "join",
    "aggregate_reconciliation": "aggregation",
}
BASELINES = ("lineage_only", "observed_divergence", "reference_assisted_divergence")


def rank(method: str, evidence: dict) -> dict:
    if not isinstance(evidence, dict):
        raise ValueError("Diagnosis expects an evidence object")
    if method == "lineage_only":
        if evidence:
            raise ValueError("Lineage-only diagnosis accepts no case evidence")
        ranking = list(reversed(STAGES))
        return {"status": "ranked", "top_stage": ranking[0], "ranking": ranking}

    if method == "observed_divergence":
        if (not evidence.keys() <= CHECK_STAGES.keys()
                or any(type(passed) is not bool for passed in evidence.values())):
            raise ValueError("Unexpected observed-divergence evidence")
        failed = {CHECK_STAGES[check] for check, passed in evidence.items() if not passed}
        ranking = [stage for stage in STAGES if stage in failed]
        return {"status": "ranked" if ranking else "unresolved",
                "top_stage": ranking[0] if ranking else None, "ranking": ranking}

    if method != "reference_assisted_divergence":
        raise ValueError("Unknown diagnosis method")
    if (not evidence.keys() <= set(STAGES)
            or any(value not in ("match", "different", "unavailable") for value in evidence.values())):
        raise ValueError("Unexpected reference-divergence evidence")
    divergent = [stage for stage in STAGES if evidence.get(stage) == "different"]
    if not divergent:
        return {"status": "unresolved", "top_stage": None, "ranking": []}
    first = divergent[0]
    earlier_unknown = [stage for stage in STAGES[:STAGES.index(first)]
                       if evidence.get(stage, "unavailable") == "unavailable"]
    if earlier_unknown:
        return {"status": "ambiguous", "top_stage": None, "ranking": earlier_unknown + divergent}
    return {"status": "ranked", "top_stage": first, "ranking": divergent}


@dataclass(frozen=True)
class ReplayMeasurement:
    residual: Mapping[str, int | None]
    peak_memory: dict | None = None


@dataclass(frozen=True)
class Intervention:
    kind: str
    replay: Callable[[], ReplayMeasurement]


def compare_replays(ranking: list[str], interventions: Mapping[str, Intervention],
                    before: Mapping[str, int | None]) -> dict:
    """Run each eligible stage at most once and retain every oracle residual."""
    if len(set(ranking)) != len(ranking) or any(stage not in STAGES for stage in ranking):
        raise ValueError("Replay ranking must contain unique pipeline stages")
    if any(stage not in STAGES or candidate.kind not in ("replace_input", "replace_transformation")
           for stage, candidate in interventions.items()):
        raise ValueError("Invalid replay intervention")
    if any(value is not None and (type(value) is not int or value < 0) for value in before.values()):
        raise ValueError("Oracle residual counts must be nonnegative integers or unavailable")

    attempts = []
    if not any(value is not None and value > 0 for value in before.values()):
        return {"status": "unresolved", "top_stage": None, "attempts": attempts,
                "reason": "no_independent_pre_intervention_discrepancy"}
    for stage in ranking:
        candidate = interventions.get(stage)
        if candidate is None:
            continue
        started = perf_counter()
        try:
            replay = candidate.replay()
        except RuntimeError:
            attempts.append({"stage": stage, "intervention": candidate.kind,
                             "elapsed_seconds": round(perf_counter() - started, 6),
                             "peak_memory": None, "residual": dict.fromkeys(before),
                             "complete_oracle_match": False, "execution_status": "failed"})
            continue
        measured = dict(replay.residual)
        if (not measured.keys() <= before.keys()
                or any(value is not None and (type(value) is not int or value < 0)
                       for value in measured.values())):
            raise ValueError("Replay oracle returned unexpected or invalid residuals")
        residual = {property_name: measured.get(property_name) for property_name in before}
        complete = all(value == 0 for value in residual.values())
        attempts.append({"stage": stage, "intervention": candidate.kind,
                         "elapsed_seconds": round(perf_counter() - started, 6),
                         "peak_memory": replay.peak_memory,
                         "residual": residual, "complete_oracle_match": complete,
                         "execution_status": "completed"})
        if complete:
            return {"status": "resolved", "top_stage": stage, "attempts": attempts}
    return {"status": "unresolved", "top_stage": None, "attempts": attempts,
            "reason": "residual_damage_or_missing_oracle_evidence" if attempts else "no_eligible_intervention"}


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in BASELINES:
        raise ValueError("Provide one diagnosis baseline")
    sys.addaudithook(_deny_ground_truth)
    print(json.dumps(rank(sys.argv[1], json.load(sys.stdin)), sort_keys=True))


if __name__ == "__main__":
    main()
