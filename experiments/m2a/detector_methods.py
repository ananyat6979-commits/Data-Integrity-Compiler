"""Evaluate one detection arm using only allowlisted run observations on stdin."""

from __future__ import annotations

import json
import sys

from dic.worker import _deny_ground_truth


ROW_CHECKS = frozenset({"source_row_count", "left_join_row_count_conservation"})
SCHEMA_CHECKS = frozenset({"physical_source_schema"})
CONTRACT_CHECKS = frozenset({
    "lookup_non_null_unique", "reference_lookup_non_null_unique",
    "left_join_row_count_conservation", "join_cardinality", "join_key_non_null",
    "unmatched_lookup_keys", "cleaning_retention_completeness", "declared_join_key_matches",
})
ADDITIONAL_CHECKS = frozenset({"source_attestation", "aggregate_reconciliation"})
FULL_CHECKS = ROW_CHECKS | SCHEMA_CHECKS | CONTRACT_CHECKS | ADDITIONAL_CHECKS
ARM_CHECKS = {
    "row_count_only": ROW_CHECKS,
    "schema_only": SCHEMA_CHECKS,
    "contract_rule_only": CONTRACT_CHECKS,
    "full_system": FULL_CHECKS,
}


def detect(observations: dict[str, bool], arm: str) -> dict:
    if arm not in ARM_CHECKS:
        raise ValueError("Unknown detection arm")
    required = ARM_CHECKS[arm]
    if not isinstance(observations, dict) or not observations.keys() <= required:
        raise ValueError("A detection arm received a field outside its evidence allowance")
    if any(type(value) is not bool for value in observations.values()):
        raise ValueError("Detection observations must be boolean check outcomes")

    failures = sorted(name for name, passed in observations.items() if not passed)
    missing = sorted(required - observations.keys())
    decision = "alert" if failures else "abstain" if missing else "pass"
    return {"decision": decision, "failed_checks": failures, "missing_checks": missing}


def main() -> None:
    if len(sys.argv) != 2:
        raise ValueError("Provide one detection arm")
    sys.addaudithook(_deny_ground_truth)
    observations = json.load(sys.stdin)
    print(json.dumps(detect(observations, sys.argv[1]), sort_keys=True))


if __name__ == "__main__":
    main()
