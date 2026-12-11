import pytest

from experiments.m2a.compare_development_diagnosis import _reference_observations
from experiments.m2a.diagnosis_methods import Intervention, ReplayMeasurement, compare_replays, rank


def test_diagnosis_baselines_use_distinct_evidence():
    lineage = rank("lineage_only", {})
    observed = rank("observed_divergence", {"aggregate_reconciliation": False})
    reference = rank("reference_assisted_divergence", {
        "ingestion": "match", "cleaning": "different", "join": "different", "aggregation": "different",
    })
    assert lineage["ranking"] == ["aggregation", "join", "cleaning", "ingestion"]
    assert observed["top_stage"] == "aggregation"
    assert reference["top_stage"] == "cleaning"
    with pytest.raises(ValueError, match="no case evidence"):
        rank("lineage_only", {"ground_truth": "cleaning"})


def test_missing_reference_evidence_does_not_fabricate_an_earliest_stage():
    result = rank("reference_assisted_divergence", {"ingestion": "match", "join": "different"})
    assert result == {"status": "ambiguous", "top_stage": None, "ranking": ["cleaning", "join"]}
    assert rank("observed_divergence", {})["status"] == "unresolved"


def test_publication_suppression_does_not_count_as_join_value_divergence():
    clean = {"source_artifacts": {"trips_sha256": "same"}, "logical_output_hashes": {
        "clean_trips": "clean", "diagnostic_join": "same", "trip_enriched": "full",
        "daily_zone_metrics": "expected",
    }}
    observed = {**clean, "logical_output_hashes": {
        **clean["logical_output_hashes"], "trip_enriched": "suppressed", "daily_zone_metrics": "different",
    }}
    evidence = _reference_observations(clean, observed, None)
    assert evidence == {"ingestion": "match", "cleaning": "match", "join": "match",
                        "aggregation": "different"}


def test_replay_requires_all_oracle_properties_and_stops_after_first_complete_match():
    attempted = []

    def attempt(stage, residual):
        def run():
            attempted.append(stage)
            return ReplayMeasurement(residual)
        return run

    result = compare_replays(["ingestion", "cleaning", "join", "aggregation"], {
        "ingestion": Intervention("replace_input", attempt("ingestion", {"rows": 1, "groups": 0})),
        "cleaning": Intervention("replace_transformation", attempt("cleaning", {"rows": 0})),
        "join": Intervention("replace_input", attempt("join", {"rows": 0, "groups": 0})),
        "aggregation": Intervention("replace_transformation", attempt("aggregation", {})),
    }, {"rows": 2, "groups": 1})
    assert attempted == ["ingestion", "cleaning", "join"]
    assert result["top_stage"] == "join"
    assert result["attempts"][1]["residual"] == {"rows": 0, "groups": None}
    assert not result["attempts"][1]["complete_oracle_match"]
    assert result["attempts"][2]["complete_oracle_match"]


def test_replay_without_preintervention_differences_has_no_causal_claim():
    def unexpected():
        pytest.fail("The replay must have an independently established discrepancy")

    result = compare_replays(["join"], {"join": Intervention("replace_input", unexpected)}, {"rows": None})
    assert result["status"] == "unresolved" and not result["attempts"]


def test_failed_replay_is_visible_and_does_not_abort_later_candidates():
    def failing():
        raise RuntimeError("Worker did not finish")

    result = compare_replays(["ingestion", "join"], {
        "ingestion": Intervention("replace_input", failing),
        "join": Intervention("replace_input", lambda: ReplayMeasurement({"rows": 0})),
    }, {"rows": 2})
    assert [item["execution_status"] for item in result["attempts"]] == ["failed", "completed"]
    assert result["top_stage"] == "join"
