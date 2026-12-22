import json
import subprocess
import sys
from pathlib import Path

import pytest

from experiments.m2a import detector_methods
from experiments.m2a.compare_development_detectors import _decisions, _failure_observations


def test_fare_reconciliation_is_only_exposed_to_the_full_arm(tmp_path):
    observations = dict.fromkeys(detector_methods.FULL_CHECKS, True)
    observations["aggregate_reconciliation"] = False
    results = _decisions(observations, tmp_path)
    assert results["full_system"] == {
        "decision": "alert", "failed_checks": ["aggregate_reconciliation"], "missing_checks": [],
    }
    assert {arm: value["decision"] for arm, value in results.items() if arm != "full_system"} == {
        "row_count_only": "pass", "schema_only": "pass", "contract_rule_only": "pass",
    }


def test_source_failure_uses_structured_observations_and_abstains_when_missing(tmp_path):
    failure = {
        "error_type": "SourceAuditMismatch",
        "source_audit_observations": {
            "expected_rows": 10, "observed_rows": 11, "schema_matches": True, "content_matches": False,
        },
    }
    results = _decisions(_failure_observations(failure), tmp_path)
    assert results["row_count_only"]["failed_checks"] == ["source_row_count"]
    assert results["schema_only"]["decision"] == "pass"
    assert results["contract_rule_only"]["decision"] == "abstain"
    unavailable = _failure_observations({"error_type": "SourceAuditMismatch"})
    assert detector_methods.detect({}, "row_count_only")["decision"] == "abstain"
    assert detector_methods.detect(unavailable, "full_system")["failed_checks"] == ["source_attestation"]
    assert _failure_observations({"error_type": "RuntimeError"}) == {}


@pytest.mark.parametrize("extraneous", ["fault_id", "ground_truth", "aggregate_reconciliation"])
def test_detector_process_rejects_extraneous_fields(tmp_path, extraneous):
    program = Path(detector_methods.__file__).resolve()
    result = subprocess.run(
        [sys.executable, str(program), "schema_only"], cwd=tmp_path, text=True, capture_output=True,
        input=json.dumps({"physical_source_schema": True, extraneous: True}),
    )
    assert result.returncode != 0
    assert "outside its evidence allowance" in result.stderr


def test_detector_process_denies_opening_ground_truth(tmp_path):
    private = tmp_path / "ground_truth.private.json"
    private.write_text('{"private": true}', encoding="utf-8")
    program = Path(detector_methods.__file__).resolve()
    # Exercise an attempted read from inside the entry point after it starts.
    script = (
        "import json, runpy, sys\n"
        "program, private = sys.argv[1:]\n"
        "def probe(_stream):\n"
        "    with open(private, encoding='utf-8') as stream:\n"
        "        return stream.read()\n"
        "json.load = probe\n"
        "sys.argv = [program, 'schema_only']\n"
        "runpy.run_path(program, run_name='__main__')\n"
    )
    result = subprocess.run([sys.executable, "-c", script, str(program), str(private)],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Detector attempted to open forbidden ground truth path" in result.stderr
