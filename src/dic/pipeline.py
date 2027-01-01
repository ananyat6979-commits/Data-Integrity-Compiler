from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import jsonschema
import psutil
import yaml

from dic import __version__

REPORT_SCHEMA = "dic-report-v2"
DEFAULT_MAX_UNMATCHED_SHARE = 0.5  # used when the contract does not set join.max_unmatched_share
DEFAULT_MAX_REJECTED_SHARE = 0.05  # used when the contract does not set cleaning.max_rejected_share
ALLOWED_OPERATORS = {"not_null", "parseable_timestamp", ">=", ">"}


def _bundled(name: str) -> Path:
    """The contracts or schemas folder: inside an installed package, or at the root of a checkout."""
    installed = Path(__file__).parent / name
    return installed if installed.is_dir() else Path(__file__).parents[2] / name


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _contract_file_sha256(path: Path) -> str:
    """Hash text with normalized newlines so Windows and Unix share one contract identity."""
    content = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(content).hexdigest()


def _normalized_json_sha256(path: Path) -> str:
    """Hash UTF-8 JSON after newline normalization for a platform-stable audit pin."""
    content = path.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def canonical_hash(rows: list[tuple[Any, ...]]) -> str:
    def norm(v: Any) -> Any:
        if v is None:
            return {"null": True}
        if isinstance(v, Decimal):
            return {"decimal": format(v, "f")}
        if hasattr(v, "isoformat"):
            return {"datetime": v.isoformat()}
        return v

    encoded = json.dumps([[norm(x) for x in row] for row in rows], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def connect() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(":memory:")


def load_contract(root: Path, version: str = "v1") -> tuple[dict[str, Any], dict[str, Any], str]:
    if version not in {"v1", "v2"}:
        raise ValueError(f"Unsupported contract version: {version}")
    contracts_root = root / "contracts"
    if not contracts_root.is_dir():
        contracts_root = _bundled("contracts")
    contract_dir = contracts_root if version == "v1" else contracts_root / version
    yaml_path = contract_dir / "pipeline.yaml"
    if not yaml_path.is_file():
        raise ValueError(f"Missing required pipeline contract: {yaml_path}")
    contract = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(contract, dict):
        raise ValueError("Pipeline contract must be a YAML mapping")
    required_settings = {"contract_id", "contract_version", "schema_file", "cleaning", "join", "schema_policy"}
    missing = required_settings - contract.keys()
    if missing:
        raise ValueError(f"Pipeline contract is missing required settings: {sorted(missing)}")
    schema_path = (contract_dir / str(contract["schema_file"])).resolve()
    if schema_path.parent != contract_dir.resolve() or not schema_path.is_file():
        raise ValueError("Contract schema_file must reference an existing file in the contracts directory")
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    if not isinstance(schema.get("columns"), dict) or not isinstance(schema.get("required_columns"), list):
        raise ValueError("Referenced schema must define columns and required_columns")
    if not set(schema["required_columns"]) <= set(schema["columns"]):
        raise ValueError("Referenced schema required_columns must be declared in columns")
    if not isinstance(schema.get("compatible_additions"), list) or not isinstance(schema.get("schema_contract"), str):
        raise ValueError("Referenced schema must define schema_contract and compatible_additions")
    if version == "v2":
        audit_ref = contract.get("source_audit")
        required_audit_fields = {"path", "sha256", "sha256_method", "audit_version", "months"}
        if not isinstance(audit_ref, dict) or not required_audit_fields <= audit_ref.keys():
            raise ValueError("Contract v2 source_audit settings are incomplete")
        if audit_ref["sha256_method"] != "utf8_lf_normalized":
            raise ValueError("Contract v2 source_audit.sha256_method is unsupported")
        audit_path = (root / str(audit_ref["path"])).resolve()
        repository_root = root.resolve()
        if repository_root not in audit_path.parents or not audit_path.is_file():
            raise ValueError("Contract v2 source_audit.path must reference an existing file inside the repository")
        observed_audit_hash = _normalized_json_sha256(audit_path)
        if observed_audit_hash != audit_ref["sha256"]:
            raise ValueError("Contract v2 source audit SHA-256 does not match the pinned digest")
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        if audit.get("audit_version") != audit_ref["audit_version"]:
            raise ValueError("Contract v2 source audit version does not match the pinned version")
        audit_months = audit.get("months")
        expected_months = audit_ref["months"]
        if not isinstance(audit_months, list) or not isinstance(expected_months, list):
            raise ValueError("Contract v2 source audit must declare month records and expected months")
        observed_months = [item.get("month") for item in audit_months if isinstance(item, dict)]
        if observed_months != expected_months or len(set(observed_months)) != len(expected_months):
            raise ValueError("Contract v2 source audit month inventory is incomplete, duplicated, or out of order")
        cohorts = audit.get("cohorts")
        if not isinstance(cohorts, list) or not cohorts:
            raise ValueError("Contract v2 source audit must define schema cohorts")
        cohort_by_id = {item.get("cohort_id"): item for item in cohorts if isinstance(item, dict)}
        cohort_months = [month for item in cohorts for month in item.get("months", [])]
        if (len(cohort_by_id) != len(cohorts) or sorted(cohort_months) != sorted(expected_months)
                or len(cohort_months) != len(set(cohort_months))):
            raise ValueError("Contract v2 audit cohorts must cover each expected month exactly once")
        for cohort in cohorts:
            signature = hashlib.sha256(json.dumps(
                cohort["columns"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if signature != cohort.get("signature") or len(cohort["columns"]) != cohort.get("column_count"):
                raise ValueError(f"Contract v2 audit cohort {cohort.get('cohort_id')} has invalid schema evidence")
        for record in audit_months:
            cohort = cohort_by_id.get(record.get("cohort_id"))
            if (cohort is None or record["month"] not in cohort["months"]
                    or record.get("schema_signature") != cohort["signature"]
                    or record.get("file") != f"yellow_tripdata_{record['month']}.parquet"
                    or not isinstance(record.get("sha256"), str) or len(record["sha256"]) != 64):
                raise ValueError(f"Contract v2 audit record is inconsistent for {record.get('month')}")
        normalization = contract.get("normalization")
        if not isinstance(normalization, dict) or not {"column_name_case", "column_aliases", "source_type_map"} <= normalization.keys():
            raise ValueError("Contract v2 normalization settings are incomplete")
        if normalization["column_name_case"] != "case_insensitive":
            raise ValueError("Contract v2 column_name_case must be case_insensitive")
        aliases = normalization["column_aliases"]
        type_map = normalization["source_type_map"]
        if not isinstance(aliases, dict) or not isinstance(type_map, dict):
            raise ValueError("Contract v2 normalization aliases and source_type_map must be mappings")
        canonical_by_fold = {name.casefold(): name for name in schema["columns"]}
        for cohort in audit.get("cohorts", []):
            mapped_names = []
            for item in cohort.get("columns", []):
                source_name = item["name"]
                canonical_name = aliases.get(source_name, canonical_by_fold.get(source_name.casefold()))
                if canonical_name not in schema["columns"]:
                    raise ValueError(f"Contract v2 does not map source column {source_name} in {cohort.get('cohort_id')}")
                mapped_names.append(canonical_name)
                allowed_source_types = type_map.get(canonical_name)
                if not isinstance(allowed_source_types, list) or item["type"] not in allowed_source_types:
                    raise ValueError(f"Contract v2 has no physical type mapping for {source_name} ({item['type']})")
            if len(mapped_names) != len(set(mapped_names)):
                raise ValueError(f"Contract v2 normalization merges source columns in {cohort.get('cohort_id')}")
            if not set(schema["required_columns"]) <= set(mapped_names):
                raise ValueError(f"Contract v2 source cohort {cohort.get('cohort_id')} lacks required semantic columns")
            if len(cohort.get("columns", [])) != cohort.get("column_count"):
                raise ValueError(f"Contract v2 source cohort {cohort.get('cohort_id')} has an invalid column count")
        if set(type_map) != set(schema["columns"]):
            raise ValueError("Contract v2 source_type_map must declare every semantic schema column")
    schema_policy_fields = {"added_optional_columns", "unrecognized_added_columns", "removed_optional_columns", "missing_required_columns"}
    policy = contract["schema_policy"]
    if not isinstance(policy, dict) or not schema_policy_fields <= policy.keys():
        raise ValueError("Contract schema_policy settings are incomplete")
    if any(value not in {"compatible", "review", "incompatible"} for value in policy.values()):
        raise ValueError("Schema policy values must be compatible, review, or incompatible")
    if not isinstance(contract["cleaning"], dict) or not {"version", "rules"} <= contract["cleaning"].keys():
        raise ValueError("Contract cleaning settings require version and rules")
    rejected_limit = contract["cleaning"].get("max_rejected_share", DEFAULT_MAX_REJECTED_SHARE)
    if isinstance(rejected_limit, bool) or not isinstance(rejected_limit, (int, float)) or not 0 <= rejected_limit <= 1:
        raise ValueError("cleaning.max_rejected_share must be a number from 0 to 1")
    rules = contract["cleaning"].get("rules")
    if not isinstance(rules, list) or not rules:
        raise ValueError("Contract cleaning.rules must be a non-empty list")
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict) or not {"id", "column", "operator"} <= rule.keys():
            raise ValueError("Each cleaning rule requires id, column, and operator fields")
        if not isinstance(rule["id"], str) or not rule["id"] or rule["id"] in seen:
            raise ValueError("Cleaning rule IDs must be non-empty and unique")
        seen.add(rule["id"])
        if rule["operator"] not in ALLOWED_OPERATORS:
            raise ValueError(f"Unsupported cleaning operator: {rule['operator']}")
        if rule["column"] not in schema["columns"]:
            raise ValueError(f"Cleaning rule {rule['id']} references unknown schema column {rule['column']}")
        if rule["operator"] in {">=", ">"} and not {"value", "cast_type"} <= rule.keys():
            raise ValueError(f"Cleaning rule {rule['id']} requires comparison value and cast_type")
        if rule["operator"] in {">=", ">"} and (isinstance(rule["value"], bool) or not isinstance(rule["value"], (int, float))):
            raise ValueError(f"Cleaning rule {rule['id']} comparison value must be numeric")
        if rule["operator"] in {">=", ">"} and rule["cast_type"] not in {"decimal_18_2", "double", "integer"}:
            raise ValueError(f"Cleaning rule {rule['id']} has an unsupported cast_type")
        if rule["operator"] not in {">=", ">"} and ({"value", "cast_type"} & rule.keys()):
            raise ValueError(f"Cleaning rule {rule['id']} does not accept comparison fields")
    join = contract["join"]
    if not isinstance(join, dict) or not {"key", "lookup_key", "cardinality", "cardinality_severity", "lookup_uniqueness_severity", "unmatched_policy", "key_non_null", "diagnostic_join"} <= join.keys():
        raise ValueError("Contract join settings are incomplete")
    if join["diagnostic_join"] != "left_preserves_all_input_rows":
        raise ValueError("join.diagnostic_join must be left_preserves_all_input_rows")
    if join["key"] != "PULocationID":
        raise ValueError("join.key must be PULocationID for the current pickup-zone aggregation")
    if join["key"] not in schema["columns"]:
        raise ValueError(f"Join key {join['key']} is not in the referenced schema")
    if join["cardinality"] not in {"many_to_one", "many_to_many"}:
        raise ValueError("join.cardinality must be many_to_one or many_to_many")
    if join["cardinality_severity"] not in {"block", "warn"} or join["lookup_uniqueness_severity"] not in {"block", "warn"}:
        raise ValueError("Join violation severities must be block or warn")
    if join["unmatched_policy"] not in {"exclude", "block"}:
        raise ValueError("join.unmatched_policy must be exclude or block")
    share = join.get("max_unmatched_share", DEFAULT_MAX_UNMATCHED_SHARE)
    if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 <= share <= 1:
        raise ValueError("join.max_unmatched_share must be a number from 0 to 1")
    if not isinstance(join["key_non_null"], bool):
        raise ValueError("join.key_non_null must be a boolean")
    if version == "v2":
        coverage = contract.get("date_coverage")
        if not isinstance(coverage, dict) or not {"rule_id", "lower_offset_days", "upper_offset_days", "upper_bound"} <= coverage.keys():
            raise ValueError("Contract v2 date_coverage settings are incomplete")
        if (coverage["rule_id"] != "far_out_pickup" or coverage["lower_offset_days"] != -1
                or coverage["upper_offset_days"] != 1 or coverage["upper_bound"] != "exclusive"
                or coverage.get("handling") != "reject_row_and_count_without_alert"):
            raise ValueError("Contract v2 date_coverage must use the declared one-day half-open window")
        evaluation = contract.get("evaluation")
        if not isinstance(evaluation, dict) or not {"exact_month_range", "distribution_month_range", "regime_boundary_month"} <= evaluation.keys():
            raise ValueError("Contract v2 evaluation settings are incomplete")
        if (evaluation["exact_month_range"] != ["2023-01", "2025-12"]
                or evaluation["distribution_month_range"] != ["2023-01", "2024-12"]
                or evaluation["regime_boundary_month"] != "2025-01"):
            raise ValueError("Contract v2 evaluation ranges must preserve the declared 36 and 24 month denominators")
    hash_payload = {"pipeline.yaml": _contract_file_sha256(yaml_path),
                    "schema": _contract_file_sha256(schema_path)}
    contract_hash = hashlib.sha256(json.dumps(hash_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return contract, schema, contract_hash


class SourceAuditMismatch(ValueError):
    """A source file failed verification against its pinned identity."""

    def __init__(self, message: str, *, observations: dict[str, Any]):
        super().__init__(message)
        self.observations = observations


def build_v2_source_provenance(root: Path, source_path: Path, month: str,
                               observed_columns: list[dict[str, str]], row_count: int) -> dict[str, Any]:
    """Validate an actual source file against the pinned M2a audit and return portable provenance."""
    contract, schema, _ = load_contract(root, version="v2")
    source_audit = contract["source_audit"]
    audit_path = root / source_audit["path"]
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    record = next((item for item in audit["months"] if item["month"] == month), None)
    if record is None:
        raise ValueError(f"Source month {month} is not included in the pinned M2a audit")
    path = source_path.resolve()
    if path.name != record["file"] or not path.is_file():
        raise ValueError(f"Source path must identify the audited file {record['file']}")
    observed_signature = hashlib.sha256(json.dumps(
        observed_columns, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    expected_cohort = next(item for item in audit["cohorts"] if item["cohort_id"] == record["cohort_id"])
    schema_matches = (observed_signature == record["schema_signature"]
                      and observed_columns == expected_cohort["columns"])
    content_matches = sha256(path) == record["sha256"] and path.stat().st_size == record["bytes"]
    if not (content_matches and row_count == record["rows"] and schema_matches):
        raise SourceAuditMismatch(
            f"Source bytes, row count, or physical schema differ from the pinned audit for {month}",
            observations={"expected_rows": record["rows"], "observed_rows": row_count,
                          "schema_matches": schema_matches, "content_matches": content_matches},
        )
    normalization = contract["normalization"]
    aliases = normalization["column_aliases"]
    canonical_by_fold = {name.casefold(): name for name in schema["columns"]}
    mappings = []
    normalized_columns = []
    for item in observed_columns:
        canonical_name = aliases.get(item["name"], canonical_by_fold.get(item["name"].casefold()))
        if canonical_name is None:
            raise ValueError(f"No semantic column mapping exists for {item['name']}")
        mappings.append({"source_name": item["name"], "source_type": item["type"],
                         "semantic_name": canonical_name, "semantic_type": schema["columns"][canonical_name]})
        normalized_columns.append({"name": canonical_name, "type": schema["columns"][canonical_name]})
    return {
        "contract_version": 2,
        "source_month": month,
        "logical_source_name": record["file"],
        "source_sha256": record["sha256"],
        "source_bytes": record["bytes"],
        "source_rows": record["rows"],
        "audit": {"version": source_audit["audit_version"], "path": source_audit["path"],
                  "sha256": source_audit["sha256"], "cohort_id": record["cohort_id"],
                  "schema_signature": record["schema_signature"]},
        "original_columns": observed_columns,
        "semantic_schema_id": schema["schema_contract"],
        "normalized_columns": normalized_columns,
        "column_mapping": mappings,
    }


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _compile_rule(rule: dict[str, Any], finite_only: bool) -> tuple[str, list[Any]]:
    column = _quote_identifier(rule["column"])
    operator = rule["operator"]
    if operator == "not_null":
        return f"{column} IS NOT NULL", []
    if operator == "parseable_timestamp":
        return f"try_cast({column} AS TIMESTAMP) IS NOT NULL", []
    sql_types = {"decimal_18_2": "DECIMAL(18,2)", "double": "DOUBLE", "integer": "BIGINT"}
    value = f"try_cast({column} AS {sql_types[rule['cast_type']]})"
    # DuckDB sorts NaN above every number, so NaN would pass any lower bound.
    finite = f" AND isfinite({value})" if finite_only and rule["cast_type"] == "double" else ""
    return f"{value} {operator} ?{finite}", [rule["value"]]


def _count_wrong_lookup_matches(con: duckdb.DuckDBPyConnection, declared_key: str) -> int:
    column = _quote_identifier(declared_key)
    return con.execute(f"""WITH available_keys AS (
        SELECT DISTINCT lookup_zone FROM lookup WHERE lookup_zone IS NOT NULL
      )
      SELECT count(*) FROM diagnostic d
      JOIN clean c USING (source_row_ordinal)
      LEFT JOIN available_keys k ON CAST(c.{column} AS INTEGER) = k.lookup_zone
      WHERE d.matched_key IS DISTINCT FROM k.lookup_zone""").fetchone()[0]


def classify_schema(schema: list[dict[str, str]], baseline: dict[str, Any] | None = None,
                    policy: dict[str, Any] | None = None) -> dict[str, Any]:
    if baseline is None:
        baseline_path = _bundled("contracts") / "tlc-yellow-v1.json"
        baseline = json.loads(baseline_path.read_text(encoding="utf8"))
    current = {item["name"]: item["type"] for item in schema}
    expected = baseline["columns"]
    required = set(baseline["required_columns"])
    missing_required = sorted(required - current.keys())
    added = sorted(current.keys() - expected.keys())
    removed = sorted(expected.keys() - current.keys())
    type_changes = sorted(name for name in current.keys() & expected.keys() if current[name] != expected[name])
    required_type_changes = sorted(name for name in type_changes if name in required)
    compatible_additions = set(baseline["compatible_additions"])
    unrecognized_additions = sorted(set(added) - compatible_additions)
    optional_removals = sorted(set(removed) - required)
    optional_type_changes = sorted(set(type_changes) - required)
    policy = policy or {"added_optional_columns": "compatible", "unrecognized_added_columns": "review",
                        "removed_optional_columns": "review", "missing_required_columns": "incompatible"}
    if missing_required or required_type_changes:
        classification = policy["missing_required_columns"]
    elif unrecognized_additions:
        classification = policy["unrecognized_added_columns"]
    elif optional_removals or optional_type_changes:
        classification = policy["removed_optional_columns"]
    elif added:
        classification = policy["added_optional_columns"]
    else:
        classification = "compatible"
    return {"schema_contract": baseline["schema_contract"], "baseline_month": baseline["baseline_month"],
            "schema_classification": classification, "missing_required_columns": missing_required,
            "added_columns": added, "removed_columns": removed, "type_changes": type_changes,
            "unrecognized_added_columns": unrecognized_additions}


def measure_peak_working_set() -> dict[str, Any]:
    system = platform.system()
    base = {"metric": "peak_working_set", "platform": platform.platform(),
            "scope": "dedicated_experiment_process"}
    try:
        if system == "Windows":
            value = getattr(psutil.Process().memory_info(), "peak_wset", None)
            if value is None:
                raise RuntimeError("psutil did not expose the Windows peak working set")
            return {**base, "status": "available", "value_bytes": int(value),
                    "method": "psutil.Process.memory_info().peak_wset", "native_units": "bytes",
                    "conversion": "none"}
        if system in {"Linux", "Darwin"}:
            import resource
            native = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            if system == "Linux":
                return {**base, "status": "available", "value_bytes": native * 1024,
                        "method": "resource.getrusage(RUSAGE_SELF).ru_maxrss", "native_units": "KiB",
                        "conversion": "KiB multiplied by 1024"}
            return {**base, "status": "available", "value_bytes": native,
                    "method": "resource.getrusage(RUSAGE_SELF).ru_maxrss", "native_units": "bytes",
                    "conversion": "none"}
        raise RuntimeError(f"No peak working-set method is implemented for {system}")
    except Exception as exc:
        return {**base, "status": "unavailable", "value_bytes": None,
                "method": "unsupported or unavailable platform counter", "native_units": None,
                "conversion": None, "reason": str(exc)}


def _monthly_source_url(month: str) -> str:
    return f"https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_{month}.parquet"


def acquire(raw_dir: Path, month: str) -> dict[str, Any]:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise ValueError("Month must use YYYY-MM format")
    raw_dir.mkdir(parents=True, exist_ok=True)
    trip = raw_dir / f"yellow_tripdata_{month}.parquet"
    lookup = raw_dir / "taxi_zone_lookup.csv"
    if not trip.is_file() or not lookup.is_file():
        raise FileNotFoundError(f"Expected {trip} and {lookup}; download official TLC files first")
    con = connect()
    cols = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{trip.as_posix()}')").fetchall()
    schema = [{"name": c[0], "type": c[1]} for c in cols]
    contract, schema_contract, contract_hash = load_contract(_bundled("contracts").parent)
    schema_result = classify_schema(schema, schema_contract, contract["schema_policy"])
    con.close()
    manifest_path = raw_dir.parent / "source-manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf8")) if manifest_path.exists() else {}
    if "months" in old:
        months = old["months"]
    elif old.get("month"):
        months = {old["month"]: old}
    else:
        months = {}
    trip_hash, lookup_hash = sha256(trip), sha256(lookup)
    previous = months.get(month, {})
    previous_sources = {item.get("path"): item for item in previous.get("sources", [])}
    same_inputs = (previous_sources.get(trip.name, {}).get("sha256") == trip_hash and
                   previous_sources.get(lookup.name, {}).get("sha256") == lookup_hash)
    retrieved_at = previous.get("retrieved_at_utc") if same_inputs else datetime.now(timezone.utc).isoformat()
    entry = {"month": month, "retrieved_at_utc": retrieved_at,
             "sources": [{"path": trip.name, "url": _monthly_source_url(month), "sha256": trip_hash},
                         {"path": lookup.name, "url": "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv", "sha256": lookup_hash}],
             "trip_schema": schema, "contract_sha256": contract_hash,
             "contract_version": contract["contract_version"], **schema_result}
    months[month] = entry
    _write_json(manifest_path, {"manifest_version": "dic-source-manifest-v1", "months": months})
    return entry

def _read_lookup(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _normalized_lookup_key(row: dict[str, str], key_column: str) -> str | None:
    raw = (row.get(key_column) or "").strip()
    if not raw:
        return None
    try:
        return str(int(raw))
    except ValueError:
        return None


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, indent=2, default=str), encoding="utf-8")


def _rows(con: duckdb.DuckDBPyConnection, query: str) -> list[tuple[Any, ...]]:
    return con.execute(query).fetchall()


# The v2 oracle rounds the exact mean half away from zero at six decimal places.
# Keep the numerator in integer millionths until the final decimal conversion.
_V2_FARE_AVERAGE = """(
    sign(sum(fare_decimal)) * (
        ((abs(sum(fare_decimal)) * 1000000)::HUGEINT + count(fare_decimal) // 2)
        // nullif(count(fare_decimal), 0)
    ) * 0.000001::DECIMAL(7,6)
)::DECIMAL(18,6)"""
_V1_FARE_AVERAGE = "avg(fare_decimal)::DECIMAL(18,6)"


def run(trips_path: Path, lookup_path: Path, root: Path, fault_id: str | None = None,
       reference_lookup: Path | None = None, _test_failpoint: str | None = None,
       contract_version: str = "v1", *, _development_override: dict | None = None,
       _reference_aggregate: Path | None = None, _reference_assessment: Path | None = None,
       _reference_join: Path | None = None, accept_schema_review: bool = False) -> dict[str, Any]:
    args = {"trips_path": str(trips_path.resolve()), "lookup_path": str(lookup_path.resolve()),
            "root": str(root.resolve()), "fault_id": fault_id,
            "reference_lookup": str(reference_lookup.resolve()) if reference_lookup else None,
            "test_failpoint": _test_failpoint, "contract_version": contract_version,
            "development_override": _development_override,
            "reference_aggregate": str(_reference_aggregate.resolve()) if _reference_aggregate else None,
            "reference_assessment": str(_reference_assessment.resolve()) if _reference_assessment else None,
            "reference_join": str(_reference_join.resolve()) if _reference_join else None,
            "accept_schema_review": accept_schema_review}
    completed = subprocess.run([sys.executable, "-m", "dic.worker"], input=json.dumps(args),
                               text=True, capture_output=True, cwd=root)
    if completed.returncode:
        raise RuntimeError(f"Isolated experiment failed: {completed.stderr.strip() or completed.stdout.strip()}")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Experiment subprocess returned invalid JSON: {completed.stdout[-1000:]}") from exc


def run_in_process(trips_path: Path, lookup_path: Path, root: Path, fault_id: str | None = None,
                   reference_lookup: Path | None = None, test_failpoint: str | None = None,
                   contract_version: str = "v1", *, development_override: dict | None = None,
                   reference_aggregate: Path | None = None, reference_assessment: Path | None = None,
                   reference_join: Path | None = None, accept_schema_review: bool = False,
                   run_id: str | None = None) -> dict[str, Any]:
    if accept_schema_review and contract_version != "v1":
        raise ValueError("Contract v2 checks the schema against its source audit, so there is no review to accept")
    replacements = [value for value in (reference_aggregate, reference_assessment, reference_join)
                    if value is not None]
    if replacements and (
        contract_version != "v2" or development_override is not None
        or len(replacements) != 1 or not replacements[0].is_file()
        or not replacements[0].resolve().is_relative_to(root.resolve())
    ):
        raise ValueError("Stage replacement requires one reference table inside its v2 replay workspace")
    override_stage = None
    selected = []
    offset_minutes = None
    if development_override is not None:
        override_stage = development_override.get("stage")
        fields = {"stage", "selected"}
        if override_stage == "cleaning_timestamp":
            fields.add("offset_minutes")
            offset_minutes = development_override.get("offset_minutes")
            if type(offset_minutes) is not int or offset_minutes not in {15, 60, 180}:
                raise ValueError("Invalid v2 pickup timestamp offset")
        if contract_version != "v2" or set(development_override) != fields:
            raise ValueError("Invalid v2 development override")
        selected = development_override["selected"]
        if (
            not isinstance(selected, list) or not selected
            or (override_stage in {"cleaning", "cleaning_timestamp", "join", "aggregation_grouping"}
                and not all(type(i) is int and i >= 0 for i in selected))
            or (override_stage == "aggregation" and not all(isinstance(i, str) for i in selected))
            or override_stage not in {"cleaning", "cleaning_timestamp", "join",
                                      "aggregation", "aggregation_grouping"}
        ):
            raise ValueError("Invalid v2 development selection")
    started = time.perf_counter()
    contract, schema_contract, contract_hash = load_contract(root, version=contract_version)
    contract_id = contract["contract_id"]
    run_id = run_id or uuid.uuid4().hex
    runs = root / "data" / "runs"
    stage = runs / run_id
    stage.mkdir(parents=True, exist_ok=False)
    con = connect()
    trips_sql = trips_path.resolve().as_posix().replace("'", "''")
    input_hash = sha256(trips_path)
    physical_schema = [
        {"name": row[0], "type": str(row[1])}
        for row in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{trips_sql}')").fetchall()
    ]
    source_provenance = None
    source_month = None
    lower_bound = upper_bound = None
    if contract_version == "v2":
        source_month_match = re.fullmatch(r"yellow_tripdata_(\d{4}-\d{2})\.parquet", trips_path.name)
        if source_month_match is None:
            raise ValueError("Contract v2 runs require a source named yellow_tripdata_YYYY-MM.parquet")
        source_month = source_month_match.group(1)
        source_rows = int(con.execute(f"SELECT count(*) FROM read_parquet('{trips_sql}')").fetchone()[0])
        source_provenance = build_v2_source_provenance(root, trips_path, source_month, physical_schema, source_rows)
        aliases = contract["normalization"]["column_aliases"]
        canonical_by_fold = {name.casefold(): name for name in schema_contract["columns"]}
        projection = []
        for item in physical_schema:
            source_name = item["name"]
            semantic_name = aliases.get(source_name, canonical_by_fold.get(source_name.casefold()))
            if semantic_name is None:
                raise ValueError(f"Contract v2 cannot normalize source column {source_name}")
            projection.append(f"{_quote_identifier(source_name)} AS {_quote_identifier(semantic_name)}")
        raw_projection = ", ".join(projection)
        con.execute(f"CREATE VIEW raw AS SELECT {raw_projection}, '{input_hash}'::VARCHAR AS source_sha256, file_row_number AS source_row_ordinal FROM read_parquet('{trips_sql}', file_row_number=true)")
    else:
        con.execute(f"CREATE VIEW raw AS SELECT *, '{input_hash}'::VARCHAR AS source_sha256, file_row_number AS source_row_ordinal FROM read_parquet('{trips_sql}', file_row_number=true)")
    # Contract v2 has already checked the file against its source audit, which is stricter.
    schema_result: dict[str, Any] = {}
    schema_failed = False
    if contract_version == "v1":
        schema_result = classify_schema(physical_schema, schema_contract, contract["schema_policy"])
        schema_failed = (schema_result["schema_classification"] == "incompatible" or
                         schema_result["schema_classification"] == "review" and not accept_schema_review)
    cols = {x[0] for x in con.execute("DESCRIBE raw").fetchall()}
    missing = set(schema_contract["required_columns"]) - cols
    if missing:
        raise ValueError(f"Incompatible TLC schema; missing required columns: {sorted(missing)}")
    join_key = contract["join"]["key"]
    if join_key not in cols:
        raise ValueError(f"Configured join key {join_key} is absent from the input schema")
    cleaning_rules = list(contract["cleaning"]["rules"])
    # The v2 reference path compares NaN the way Polars does, so v2 keeps the plain comparison.
    compiled_rules = [_compile_rule(rule, finite_only=contract_version == "v1") for rule in cleaning_rules]
    if contract_version == "v2":
        date_rule = contract["date_coverage"]
        date_rule_id = date_rule["rule_id"]
        if any(rule["id"] == date_rule_id for rule in cleaning_rules):
            raise ValueError(f"Contract v2 date rule ID duplicates a cleaning rule: {date_rule_id}")
        month_start = datetime.strptime(source_month + "-01", "%Y-%m-%d")
        lower_bound = month_start + timedelta(days=date_rule["lower_offset_days"])
        if month_start.month == 12:
            next_month_start = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month_start = month_start.replace(month=month_start.month + 1)
        upper_bound = next_month_start + timedelta(days=date_rule["upper_offset_days"])
        pickup_ts = f"try_cast({_quote_identifier('tpep_pickup_datetime')} AS TIMESTAMP)"
        date_predicate = f"{pickup_ts} >= ? AND {pickup_ts} < ?"
        cleaning_rules.append({"id": date_rule_id, "column": "tpep_pickup_datetime", "operator": "date_window"})
        compiled_rules.append((date_predicate, [lower_bound, upper_bound]))
    predicates, params = zip(*compiled_rules)
    failed_case_parts = []
    case_params: list[Any] = []
    for rule, (predicate, rule_params) in zip(cleaning_rules, zip(predicates, params)):
        if override_stage == "cleaning" and rule["id"] == "nonnegative_fare":
            predicate = f"({predicate}) AND NOT contains(?::BIGINT[], source_row_ordinal)"
            rule_params = [*rule_params, selected]
        # IS NOT TRUE, because NOT (NULL >= 0) is NULL and the row would pass.
        failed_case_parts.append(f"WHEN ({predicate}) IS NOT TRUE THEN ?")
        case_params.extend(rule_params)
        case_params.append(rule["id"])
    first_failure_sql = "CASE " + " ".join(failed_case_parts) + " ELSE NULL END"
    pickup_column = _quote_identifier("tpep_pickup_datetime")
    fare_column = _quote_identifier("fare_amount")
    zone_column = _quote_identifier("PULocationID")
    join_column = _quote_identifier(join_key)
    cleaning_input = "raw"
    if override_stage == "cleaning_timestamp":
        con.execute("""CREATE TEMP TABLE shifted_pickups AS
          SELECT r.* REPLACE (
            CASE WHEN selected.source_row_ordinal IS NOT NULL
              THEN r.tpep_pickup_datetime + (? * INTERVAL '1 minute')
              ELSE r.tpep_pickup_datetime END AS tpep_pickup_datetime
          )
          FROM raw r LEFT JOIN (
            SELECT DISTINCT unnest(?::BIGINT[]) AS source_row_ordinal
          ) selected USING (source_row_ordinal)
        """, [offset_minutes, selected])
        cleaning_input = "shifted_pickups"
    clean_select = f"SELECT *, try_cast({zone_column} AS INTEGER) AS pickup_zone, try_cast({join_column} AS INTEGER) AS join_key, CAST(date_trunc('day', try_cast({pickup_column} AS TIMESTAMP)) AS DATE) AS pickup_date, try_cast({fare_column} AS DECIMAL(18,2)) AS fare_decimal FROM {cleaning_input}"
    if reference_assessment is None:
        con.execute(f"CREATE TEMP TABLE assessed AS SELECT *, {first_failure_sql} AS first_failed_rule FROM ({clean_select}) clean_source", case_params)
    else:
        con.execute("""CREATE TEMP TABLE reference_assessed AS
          SELECT source_row_ordinal::BIGINT AS source_row_ordinal,
          first_failed_rule::VARCHAR AS first_failed_rule FROM read_parquet(?)""",
                    [str(reference_assessment.resolve())])
        total, distinct_ordinals, lower, upper = con.execute("""SELECT count(*),
          count(DISTINCT source_row_ordinal), min(source_row_ordinal), max(source_row_ordinal)
          FROM reference_assessed""").fetchone()
        if (total != source_rows or distinct_ordinals != source_rows
                or (source_rows > 0 and (lower, upper) != (0, source_rows - 1))):
            raise ValueError("Reference assessment must cover each input ordinal exactly once")
        rule_ids = [rule["id"] for rule in cleaning_rules]
        if con.execute("""SELECT 1 FROM reference_assessed WHERE first_failed_rule IS NOT NULL
          AND NOT contains(?::VARCHAR[], first_failed_rule) LIMIT 1""", [rule_ids]).fetchone():
            raise ValueError("Reference assessment contains an undeclared cleaning rule")
        con.execute(f"""CREATE TEMP TABLE assessed AS SELECT clean_source.*, r.first_failed_rule
          FROM ({clean_select}) clean_source JOIN reference_assessed r USING (source_row_ordinal)""")
    con.execute("CREATE TEMP VIEW clean AS SELECT * FROM assessed WHERE first_failed_rule IS NULL")
    rejected_by_rule = {rule_id: count for rule_id, count in con.execute("SELECT first_failed_rule, count(*) FROM assessed WHERE first_failed_rule IS NOT NULL GROUP BY 1").fetchall()}
    rejected_by_rule = {rule["id"]: int(rejected_by_rule.get(rule["id"], 0)) for rule in cleaning_rules}
    clean_n = con.execute("SELECT count(*) FROM clean").fetchone()[0]
    raw_n = con.execute("SELECT count(*) FROM raw").fetchone()[0]
    if raw_n - clean_n != sum(rejected_by_rule.values()):
        raise RuntimeError("Per-rule first-failure counts do not reconcile to total rejected rows")
    retention_missing_rows = 0
    retention_unexpected_rows = 0
    retention_duplicate_ordinals = 0
    retention_failed = False
    retention_seconds = 0.0
    if contract_version == "v2":
        retention_started = time.perf_counter()
        # Re-evaluate the contract predicate independently of the materializing
        # cleaning branch, then compare source ordinals in both directions.
        expected_predicates, expected_params = zip(*compiled_rules)
        expected_sql = " AND ".join(f"({predicate})" for predicate in expected_predicates)
        flattened_params = [value for rule_params in expected_params for value in rule_params]
        retention_missing_rows, retention_unexpected_rows, retention_duplicate_ordinals = con.execute(
            f"""WITH expected AS (
                SELECT source_row_ordinal FROM raw WHERE {expected_sql}
            ), missing AS (
                SELECT e.source_row_ordinal FROM expected e
                LEFT JOIN clean c USING (source_row_ordinal)
                WHERE c.source_row_ordinal IS NULL
            ), unexpected AS (
                SELECT c.source_row_ordinal FROM clean c
                LEFT JOIN expected e USING (source_row_ordinal)
                WHERE e.source_row_ordinal IS NULL
            ), duplicates AS (
                SELECT source_row_ordinal FROM clean
                GROUP BY source_row_ordinal HAVING count(*) > 1
            )
            SELECT (SELECT count(*) FROM missing),
                   (SELECT count(*) FROM unexpected),
                   (SELECT count(*) FROM duplicates)""",
            flattened_params,
        ).fetchone()
        retention_missing_rows = int(retention_missing_rows)
        retention_unexpected_rows = int(retention_unexpected_rows)
        retention_duplicate_ordinals = int(retention_duplicate_ordinals)
        retention_failed = bool(
            retention_missing_rows or retention_unexpected_rows or retention_duplicate_ordinals
        )
        retention_seconds = time.perf_counter() - retention_started
    validation_started = time.perf_counter()
    lookup_rows = _read_lookup(lookup_path)
    reference_lookup = reference_lookup or lookup_path
    reference_rows = _read_lookup(reference_lookup)
    # Preserve original values/attributes; only normalize the join key for comparison.
    key_counts: dict[str, int] = {}
    null_keys = 0
    for row in lookup_rows:
        key = _normalized_lookup_key(row, contract["join"]["lookup_key"])
        if key is None:
            null_keys += 1
        else:
            key_counts[key] = key_counts.get(key, 0) + 1
    duplicates = {k: n for k, n in key_counts.items() if n > 1}
    reference_counts: dict[str, int] = {}
    reference_nulls = 0
    for row in reference_rows:
        key = _normalized_lookup_key(row, contract["join"]["lookup_key"])
        if key is None:
            reference_nulls += 1
        else:
            reference_counts[key] = reference_counts.get(key, 0) + 1
    preexisting_duplicates = {k: n for k, n in reference_counts.items() if n > 1}
    lookup_sql = lookup_path.resolve().as_posix().replace("'", "''")
    lookup_key = contract["join"]["lookup_key"]
    if lookup_key != "LocationID":
        lookup_columns = {row[0] for row in con.execute(f"DESCRIBE SELECT * FROM read_csv_auto('{lookup_sql}', all_varchar=true)").fetchall()}
        if lookup_key not in lookup_columns:
            raise ValueError(f"Configured lookup key {lookup_key} is absent from lookup file")
    con.execute(f"CREATE TABLE lookup AS SELECT try_cast({_quote_identifier(lookup_key)} AS INTEGER) AS lookup_zone, * FROM read_csv_auto('{lookup_sql}', all_varchar=true)")
    # Keep the diagnostic join available even when publication is blocked.
    join_expression = "c.join_key"
    join_selection = ""
    join_params = []
    if override_stage == "join":
        join_selection = """LEFT JOIN (
          SELECT DISTINCT unnest(?::BIGINT[]) AS source_row_ordinal
        ) selected USING (source_row_ordinal)"""
        join_expression = """CASE WHEN selected.source_row_ordinal IS NOT NULL
          THEN CAST(c.DOLocationID AS INTEGER) ELSE c.join_key END"""
        join_params = [selected]
    if reference_join is None:
        con.execute(f"""CREATE TABLE diagnostic AS SELECT c.source_sha256, c.source_row_ordinal,
          c.pickup_zone, c.pickup_date, c.fare_decimal, l.lookup_zone AS matched_key, l.Zone AS zone_name
          FROM clean c {join_selection}
          LEFT JOIN lookup l ON ({join_expression})=l.lookup_zone""", join_params)
    else:
        con.execute("""CREATE TEMP TABLE reference_join_rows AS
          SELECT source_row_ordinal::BIGINT AS source_row_ordinal, matched_key::INTEGER AS matched_key,
            zone_name::VARCHAR AS zone_name FROM read_parquet(?)""", [str(reference_join.resolve())])
        mismatch = con.execute("""WITH expected AS (
          SELECT c.source_row_ordinal, l.lookup_zone AS matched_key, l.Zone AS zone_name
          FROM clean c LEFT JOIN lookup l ON c.join_key=l.lookup_zone
        ), missing AS (
          SELECT * FROM expected EXCEPT ALL SELECT * FROM reference_join_rows
        ), unexpected AS (
          SELECT * FROM reference_join_rows EXCEPT ALL SELECT * FROM expected
        )
        SELECT 1 FROM (SELECT * FROM missing UNION ALL SELECT * FROM unexpected) LIMIT 1""").fetchone()
        if mismatch:
            raise ValueError("Reference join differs from the declared lookup matches")
        con.execute("""CREATE TABLE diagnostic AS SELECT c.source_sha256, c.source_row_ordinal,
          c.pickup_zone, c.pickup_date, c.fare_decimal, r.matched_key, r.zone_name
          FROM clean c JOIN reference_join_rows r USING (source_row_ordinal)""")
    diagnostic_n = con.execute("SELECT count(*) FROM diagnostic").fetchone()[0]
    matched = con.execute("SELECT count(*) FROM diagnostic WHERE matched_key IS NOT NULL").fetchone()[0]
    unmatched = con.execute("SELECT count(*) FROM diagnostic WHERE matched_key IS NULL").fetchone()[0]
    multi = con.execute("SELECT count(*) FROM (SELECT source_row_ordinal FROM diagnostic GROUP BY 1 HAVING count(*) > 1)").fetchone()[0]
    input_counts_by_key = {str(k): n for k, n in con.execute("SELECT join_key, count(*) FROM clean GROUP BY 1").fetchall()}
    injected_like_duplicates = {k: n for k, n in duplicates.items() if reference_counts.get(k) == 1}
    expected_extra_rows = sum(input_counts_by_key.get(k, 0) * (n - 1) for k, n in injected_like_duplicates.items())
    join_settings = contract["join"]
    null_join_rows = con.execute("SELECT count(*) FROM clean WHERE join_key IS NULL").fetchone()[0]
    uniqueness_failed = bool(null_keys or duplicates or reference_nulls or preexisting_duplicates)
    cardinality_failed = join_settings["cardinality"] == "many_to_one" and multi > 0
    expected_diagnostic_n = clean_n if join_settings["cardinality"] == "many_to_one" else sum(
        count * max(key_counts.get(key, 0), 1) for key, count in input_counts_by_key.items())
    conservation_failed = diagnostic_n != expected_diagnostic_n
    unmatched_failed = unmatched > 0 and join_settings["unmatched_policy"] == "block"
    wrong_join_key_rows = 0
    if contract_version == "v2":
        wrong_join_key_rows = _count_wrong_lookup_matches(con, join_key)
    blocking_failures = [
        uniqueness_failed and join_settings["lookup_uniqueness_severity"] == "block",
        cardinality_failed and join_settings["cardinality_severity"] == "block",
        conservation_failed and join_settings["cardinality_severity"] == "block",
        unmatched_failed,
        bool(null_join_rows) and join_settings["key_non_null"],
        bool(wrong_join_key_rows),
    ]
    unmatched_share = unmatched / diagnostic_n if diagnostic_n else 0.0
    max_unmatched_share = join_settings.get("max_unmatched_share", DEFAULT_MAX_UNMATCHED_SHARE)
    share_failed = unmatched_share > max_unmatched_share
    rejected_share = (raw_n - clean_n) / raw_n if raw_n else 0.0
    max_rejected_share = contract["cleaning"].get("max_rejected_share", DEFAULT_MAX_REJECTED_SHARE)
    rejected_failed = rejected_share > max_rejected_share
    join_failed = any(blocking_failures)
    contract_failed = join_failed
    if contract_version == "v1":
        contract_failed = join_failed or schema_failed or share_failed or rejected_failed or matched == 0
    fare_average = _V2_FARE_AVERAGE if contract_version == "v2" else _V1_FARE_AVERAGE
    deltas = _aggregate_deltas(con, duplicates, fare_average)
    validation_seconds = time.perf_counter() - validation_started
    current_path = root / "data" / "published" / "CURRENT"
    pointer_before = json.loads(current_path.read_text(encoding="utf8")).get("run_id") if current_path.exists() else None
    con.execute("""CREATE TABLE trip_enriched AS SELECT * FROM diagnostic WHERE matched_key IS NOT NULL
      AND NOT ?""", [contract_failed])
    # If blocked, keep a candidate for evidence only; no promotion occurs below.
    revenue = "sum(fare_decimal)::DECIMAL(18,2)"
    aggregation_source = "diagnostic"
    aggregation_params = []
    if override_stage == "aggregation":
        cents = "(abs(sum(fare_decimal)) * 100)::HUGEINT"
        count = "count(fare_decimal)"
        mean_at_cents = (
            f"(sign(sum(fare_decimal)) * (({cents} + {count} // 2) // nullif({count}, 0))"
            " * 0.01::DECIMAL(3,2))::DECIMAL(18,2)"
        )
        revenue = (
            "CASE WHEN contains(?::VARCHAR[], concat(pickup_date, '|', pickup_zone)) "
            f"THEN {mean_at_cents} ELSE {revenue} END"
        )
        aggregation_params = [selected]
    elif override_stage == "aggregation_grouping":
        aggregation_source = """(
          SELECT d.* REPLACE (
            CASE WHEN selected.source_row_ordinal IS NOT NULL
              THEN CAST(c.tpep_dropoff_datetime AS DATE) ELSE d.pickup_date END AS pickup_date
          )
          FROM diagnostic d
          JOIN clean c USING (source_row_ordinal)
          LEFT JOIN (SELECT DISTINCT unnest(?::BIGINT[]) AS source_row_ordinal) selected
            USING (source_row_ordinal)
        ) candidate"""
        aggregation_params = [selected]
    if reference_aggregate is None:
        con.execute(f"""CREATE TABLE daily_zone_metrics AS SELECT pickup_date, pickup_zone,
          count(*)::BIGINT AS trip_count, {revenue} AS revenue,
          {fare_average} AS average_fare
          FROM {aggregation_source} WHERE matched_key IS NOT NULL GROUP BY 1,2 ORDER BY 1,2""",
                    aggregation_params)
    else:
        con.execute("""CREATE TABLE daily_zone_metrics AS
          SELECT pickup_date::DATE AS pickup_date, pickup_zone::INTEGER AS pickup_zone,
            trip_count::BIGINT AS trip_count, revenue::DECIMAL(18,2) AS revenue,
            average_fare::DECIMAL(18,6) AS average_fare FROM read_parquet(?)""",
                    [str(reference_aggregate.resolve())])
        if con.execute("""SELECT 1 FROM daily_zone_metrics
          GROUP BY pickup_date, pickup_zone HAVING count(*) > 1 LIMIT 1""").fetchone():
            raise ValueError("Reference aggregate contains duplicate date and zone keys")
    aggregation_mismatch_groups = 0
    aggregation_failed = False
    if contract_version == "v2":
        aggregation_validation_started = time.perf_counter()
        # The diagnostic rows are the aggregate's input. The publication policy
        # can empty trip_enriched after a join block without changing these rows.
        aggregation_mismatch_groups = int(con.execute(f"""WITH expected AS (
          SELECT pickup_date, pickup_zone, count(*)::BIGINT AS trip_count,
            sum(fare_decimal)::DECIMAL(18,2) AS revenue, {fare_average} AS average_fare
          FROM diagnostic WHERE matched_key IS NOT NULL GROUP BY 1,2
        )
        SELECT count(*) FROM expected e FULL OUTER JOIN daily_zone_metrics o
          USING (pickup_date, pickup_zone)
        WHERE e.trip_count IS DISTINCT FROM o.trip_count
          OR e.revenue IS DISTINCT FROM o.revenue
          OR e.average_fare IS DISTINCT FROM o.average_fare""").fetchone()[0])
        aggregation_failed = aggregation_mismatch_groups > 0
        contract_failed = contract_failed or retention_failed or aggregation_failed
        validation_seconds += retention_seconds + time.perf_counter() - aggregation_validation_started
    # Stream stage outputs to Parquet inside DuckDB (no Python-side row materialization) and compute
    # an order-independent logical hash per table: row count + sum of per-row value hashes.
    # Values (decimals, nulls, dates) are hashed as values, never as file bytes.
    outputs: dict[str, str] = {}
    materialization_started = time.perf_counter()
    for name, order in [("clean_trips", "source_row_ordinal"), ("diagnostic_join", "source_row_ordinal, matched_key"),
                        ("trip_enriched", "source_row_ordinal, matched_key"), ("daily_zone_metrics", "pickup_date, pickup_zone")]:
        src = {"clean_trips": "(SELECT source_sha256, source_row_ordinal, pickup_zone, pickup_date, fare_decimal FROM clean)",
               "diagnostic_join": "diagnostic", "trip_enriched": "trip_enriched", "daily_zone_metrics": "daily_zone_metrics"}[name]
        target = (stage / f"{name}.parquet").as_posix().replace("'", "''")
        con.execute(f"COPY (SELECT * FROM {src} ORDER BY {order}) TO '{target}' (FORMAT PARQUET)")
        if test_failpoint == "after_first_materialization" and name == "clean_trips":
            raise RuntimeError("injected failure after first output materialization")
        n, h = con.execute(f"SELECT count(*), coalesce(sum(hash(t)::HUGEINT), 0) FROM {src} t").fetchone()
        outputs[name] = f"rows={n};logical_hash={h}"
    output_materialization_seconds = time.perf_counter() - materialization_started
    counts = {"raw_trips": raw_n, "clean_trips": clean_n, "diagnostic_left_join": diagnostic_n,
              "matched_rows": matched, "unmatched_rows": unmatched, "multiple_match_input_rows": multi}
    report = {"schema_version": REPORT_SCHEMA, "run_id": run_id, "fault_id": fault_id,
      "source_artifacts": {"trips_sha256": input_hash, "lookup_sha256": sha256(lookup_path),
                           "reference_lookup_sha256": sha256(reference_lookup),
                           "contract_sha256": contract_hash},
      "contract_id": contract_id, "contract_version": contract["contract_version"],
      "contract_hash": contract_hash,
      "outcome": "blocked" if contract_failed else "passed",
      "cleaning": {"rejection_attribution": "first_failing_rule", "total_rejected_rows": raw_n-clean_n,
                   "rejected_rows_by_rule": rejected_by_rule},
      "checks": [{"id":"lookup_non_null_unique","severity":join_settings["lookup_uniqueness_severity"],"passed":not uniqueness_failed,"null_key_rows":null_keys,"duplicate_keys":duplicates},
                 {"id":"reference_lookup_non_null_unique","severity":join_settings["lookup_uniqueness_severity"],"passed":not bool(reference_nulls or preexisting_duplicates),"null_key_rows":reference_nulls,"duplicate_keys":preexisting_duplicates},
                 {"id":"left_join_row_count_conservation","severity":join_settings["cardinality_severity"],"passed":not conservation_failed,"input_rows":clean_n,"expected_rows":expected_diagnostic_n,"observed_rows":diagnostic_n},
                 {"id":"join_cardinality","severity":join_settings["cardinality_severity"],"passed":not cardinality_failed,"policy":join_settings["cardinality"],"multiple_match_input_rows":multi},
                 {"id":"join_key_non_null","severity":"block" if join_settings["key_non_null"] else "warn","passed":not bool(null_join_rows),"null_key_rows":null_join_rows,"key":join_key},
                 {"id":"unmatched_lookup_keys","severity":"block" if join_settings["unmatched_policy"] == "block" else "info","passed":not unmatched_failed,"policy":join_settings["unmatched_policy"],"unmatched_rows":unmatched}]
                 + ([{"id":"cleaning_retention_completeness","severity":"block","passed":not retention_failed,
                       "missing_expected_rows":retention_missing_rows,"unexpected_rows":retention_unexpected_rows,
                       "duplicate_source_ordinals":retention_duplicate_ordinals},
                     {"id":"declared_join_key_matches","severity":"block","passed":not wrong_join_key_rows,
                       "mismatched_rows":wrong_join_key_rows,"key":join_key},
                     {"id":"aggregate_reconciliation","severity":"block","passed":not aggregation_failed,
                       "mismatched_groups":aggregation_mismatch_groups}]
                    if contract_version == "v2" else
                    [{"id":"schema_policy","severity":"block","passed":not schema_failed,"review_accepted":accept_schema_review,**schema_result},
                     {"id":"rejected_share","severity":"block","passed":not rejected_failed,"rejected_share":round(rejected_share,6),"maximum":max_rejected_share},
                     {"id":"unmatched_share","severity":"block","passed":not share_failed,"unmatched_share":round(unmatched_share,6),"maximum":max_unmatched_share},
                     {"id":"output_not_empty","severity":"block","passed":matched > 0,"matched_rows":matched}]),
      "evidence":{"matched_rows":matched,"unmatched_rows":unmatched,"multiple_match_input_rows":multi,
                  "affected_key": next(iter(injected_like_duplicates), None),
                  "key_multiplicities":{"lookup": duplicates, "original_reference": reference_counts},
                  "affected_input_rows": sum(input_counts_by_key.get(k, 0) for k in injected_like_duplicates),
                  "preexisting_source_violations":{"null_key_rows":reference_nulls,"duplicate_keys":preexisting_duplicates},
                  "earliest_divergence":("clean_trips" if retention_failed else
                    ("diagnostic_join" if contract_version == "v2" else "trip_enriched") if join_failed else
                    "daily_zone_metrics" if aggregation_failed else None),
                  "suspected_transformation":("contract_v2_cleaning_predicate" if retention_failed else
                    "pickup_zone_lookup_join" if join_failed else
                    "daily_zone_aggregation" if aggregation_failed else None),
                  "attribution":(("inferred from the first failed integrity check" if contract_version == "v2"
                    else "inferred from join contract and cardinality evidence") if join_failed or retention_failed or aggregation_failed else "none"),
                  "diagnostic_limitations":["single batch run; no temporal divergence tracking", "join fault localization is not a root-cause accuracy benchmark"]},
      "expected_observed":{"expected_clean_output_rows":clean_n,"observed_diagnostic_output_rows":diagnostic_n,
                            "expected_row_inflation_from_new_duplicate_keys":expected_extra_rows,
                            "observed_row_inflation":diagnostic_n-clean_n,"row_inflation":diagnostic_n-clean_n,
                            "formula":"sum(N_k * (lookup_multiplicity - reference_multiplicity))"},
      "downstream_aggregate_deltas": deltas, "publication":{"decision":"blocked" if contract_failed else "published","pointer_before":pointer_before,"pointer_after":pointer_before if contract_failed else run_id},
      "runtimes_seconds":{"total_pipeline_seconds":round(time.perf_counter()-started,6),
                           "validation_seconds":round(validation_seconds,6),
                           "output_materialization_seconds":round(output_materialization_seconds,6),
                           "publication_seconds":0.0},
      "peak_memory": measure_peak_working_set(),
      "versions":{"compiler":__version__,"python":platform.python_version(),"duckdb":duckdb.__version__,"contract":str(contract["contract_version"]),"cleaning":str(contract["cleaning"]["version"])},
      "row_counts":{**counts,"enriched_candidate_rows":con.execute("SELECT count(*) FROM trip_enriched").fetchone()[0]},
      "logical_output_hashes":outputs}
    if contract_version == "v2":
        report["source_month"] = source_month
        report["source_provenance"] = source_provenance
        report["date_coverage"] = {
            "rule_id": contract["date_coverage"]["rule_id"],
            "lower_bound_inclusive": lower_bound.isoformat(sep=" "),
            "upper_bound_exclusive": upper_bound.isoformat(sep=" "),
            "handling": contract["date_coverage"]["handling"],
            "rejected_rows": rejected_by_rule[contract["date_coverage"]["rule_id"]],
            "alerts": 0,
        }
    validate_report(report)
    manifest = {"manifest_version": "dic-manifest-v1", "run_id": run_id,
                "inputs": {"trips_sha256": input_hash, "lookup_sha256": sha256(lookup_path),
                           "reference_lookup_sha256": sha256(reference_lookup)},
                "versions": report["versions"], "contract_id": contract_id,
                "contract_version": contract["contract_version"], "contract_sha256": contract_hash,
                "configuration_version": "pipeline-v2", "row_counts": counts,
                "logical_output_hashes": outputs}
    if contract_version == "v2":
        manifest["source_month"] = source_month
        manifest["source_provenance"] = source_provenance
    _write_json(stage / "manifest.json", manifest)
    _write_json(stage / "report.json", report)
    if not contract_failed:
        if test_failpoint == "invalid_publication_report":
            report["schema_version"] = "invalid-report-version"
        _publish(stage, root / "data" / "published", run_id, report)
    con.close()
    return report


def validate_report(report: dict[str, Any]) -> None:
    schema_path = _bundled("schemas") / "report-v2.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(report, schema)


def collect_orphaned_staging(root: Path, older_than_hours: float = 24, delete: bool = False) -> dict[str, Any]:
    """List or remove old, incomplete run directories; completed evidence is never collected."""
    root = root.resolve()
    if not (root / ".git").exists() or not (root / "pyproject.toml").is_file():
        raise ValueError("Garbage collection requires the repository root containing .git and pyproject.toml")
    if older_than_hours <= 0:
        raise ValueError("older_than_hours must be positive")
    data = root / "data"
    runs = data / "runs"
    published = data / "published"
    for directory in (data, runs, published):
        if directory.is_symlink():
            raise ValueError("Garbage collection refuses symlinked data, run, or publication directories")
        if directory.exists() and not directory.resolve().is_relative_to(root):
            raise ValueError("Garbage collection refuses paths outside the repository root")
    def read_current() -> str | None:
        path = published / "CURRENT"
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink() or not path.is_file():
            raise ValueError("Garbage collection refuses an invalid CURRENT pointer")
        try:
            pointer = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            raise ValueError("Garbage collection cannot read CURRENT; refusing deletion") from exc
        except json.JSONDecodeError as exc:
            raise ValueError("Garbage collection found a malformed CURRENT pointer; refusing deletion") from exc
        run_id = pointer.get("run_id") if isinstance(pointer, dict) else None
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("Garbage collection found a malformed CURRENT pointer; refusing deletion")
        return run_id

    current_id = read_current()
    published_ids = {p.name for p in published.iterdir() if p.is_dir()} if published.is_dir() else set()
    cutoff = time.time() - older_than_hours * 3600
    candidates: list[Path] = []
    if runs.is_dir():
        for path in runs.iterdir():
            if (path.is_symlink() or not path.is_dir() or
                    not re.fullmatch(r"[0-9a-f]{32}", path.name) or
                    path.name == current_id or path.name in published_ids):
                continue
            if (path / "report.json").exists() or (path / "manifest.json").exists():
                continue
            try:
                if path.stat().st_mtime <= cutoff:
                    candidates.append(path)
            except FileNotFoundError:
                continue

    required_tables = {"clean_trips.parquet", "trip_enriched.parquet", "daily_zone_metrics.parquet"}
    if published.is_dir():
        for path in published.iterdir():
            if path.is_symlink():
                continue
            if path.is_dir() and re.fullmatch(r"[0-9a-f]{32}", path.name) and path.name != current_id:
                complete = ((path / "manifest.json").is_file() and (path / "report.json").is_file()
                            and required_tables <= {child.name for child in path.iterdir() if child.is_file()})
                if not complete:
                    try:
                        if path.stat().st_mtime <= cutoff:
                            candidates.append(path)
                    except FileNotFoundError:
                        continue
            elif path.is_file() and (path.name == "CURRENT.tmp" or
                                     re.fullmatch(r"CURRENT\.[0-9a-f]{32}\.tmp", path.name)):
                try:
                    if path.stat().st_mtime <= cutoff:
                        candidates.append(path)
                except FileNotFoundError:
                    continue

    removed: list[str] = []
    if delete:
        for path in candidates:
            # Recheck selection and references immediately before deletion.
            current_id = read_current()
            published_ids = {p.name for p in published.iterdir() if p.is_dir()} if published.is_dir() else set()
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                continue
            try:
                if path.stat().st_mtime > cutoff:
                    continue
            except FileNotFoundError:
                continue
            relative = path.relative_to(root)
            if relative.parent == Path("data/runs"):
                if (path.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", path.name) or
                        path.name == current_id or path.name in published_ids or not path.is_dir()):
                    continue
                if (path / "report.json").exists() or (path / "manifest.json").exists():
                    continue
                shutil.rmtree(path)
            elif relative.parent == Path("data/published") and path.is_dir():
                if (path.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", path.name) or
                        path.name == current_id):
                    continue
                complete = ((path / "manifest.json").is_file() and (path / "report.json").is_file()
                            and required_tables <= {child.name for child in path.iterdir() if child.is_file()})
                if complete:
                    continue
                shutil.rmtree(path)
            elif relative.parent == Path("data/published") and path.is_file():
                if path.name != "CURRENT.tmp" and not re.fullmatch(r"CURRENT\.[0-9a-f]{32}\.tmp", path.name):
                    continue
                shutil.rmtree(path, ignore_errors=True) if path.is_dir() else path.unlink(missing_ok=True)
            else:
                continue
            removed.append(relative.as_posix())
    return {"mode": "delete" if delete else "dry_run",
            "older_than_hours": older_than_hours,
            "candidates": [p.relative_to(root).as_posix() for p in candidates], "removed": removed}


def _publish(stage: Path, published: Path, run_id: str, report: dict[str, Any], failpoint: str | None = None) -> None:
    try:
        _publish_impl(stage, published, run_id, report, failpoint)
    except Exception:
        current = published / "CURRENT"
        selected = None
        if current.is_file():
            try:
                selected = json.loads(current.read_text(encoding="utf-8")).get("run_id")
            except (OSError, json.JSONDecodeError):
                pass
        if selected != run_id:
            shutil.rmtree(published / run_id, ignore_errors=True)
            (published / f"CURRENT.{run_id}.tmp").unlink(missing_ok=True)
            (published / "CURRENT.tmp").unlink(missing_ok=True)
        raise


def _publish_impl(stage: Path, published: Path, run_id: str, report: dict[str, Any], failpoint: str | None = None) -> None:
    publication_started = time.perf_counter()
    published.mkdir(parents=True, exist_ok=True)
    version = published / run_id
    shutil.copytree(stage, version)
    manifest = {"manifest_version": "dic-publication-v1", "run_id": run_id,
                "tables": ["clean_trips", "trip_enriched", "daily_zone_metrics"],
                "hashes": report["logical_output_hashes"], "inputs": report.get("source_artifacts", {}),
                "versions": report.get("versions", {}), "contract_id": report.get("contract_id"),
                "contract_version": report.get("contract_version"), "contract_sha256": report.get("contract_hash"),
                "configuration_version": "pipeline-v2"}
    candidate = published / f"CURRENT.{run_id}.tmp"
    report["runtimes_seconds"]["publication_seconds"] = round(time.perf_counter() - publication_started, 6)
    report["runtimes_seconds"]["total_pipeline_seconds"] = round(report["runtimes_seconds"]["total_pipeline_seconds"] + report["runtimes_seconds"]["publication_seconds"], 6)
    manifest["runtimes_seconds"] = report["runtimes_seconds"]
    validate_report(report)
    _write_json(stage / "report.json", report)
    _write_json(version / "report.json", report)
    stage_manifest_path = stage / "manifest.json"
    version_manifest_path = version / "manifest.json"
    _write_json(stage_manifest_path, {**json.loads(stage_manifest_path.read_text(encoding="utf8")), "runtimes_seconds": report["runtimes_seconds"]})
    _write_json(version_manifest_path, {**json.loads(version_manifest_path.read_text(encoding="utf8")), "runtimes_seconds": report["runtimes_seconds"]})
    _write_json(candidate, manifest)
    if failpoint == "before_pointer_swap":
        raise RuntimeError("simulated interruption before atomic manifest-pointer swap")
    current_tmp = published / "CURRENT.tmp"
    shutil.copyfile(candidate, current_tmp)
    os.replace(current_tmp, published / "CURRENT")
    candidate.unlink(missing_ok=True)


def _aggregate_deltas(con: duckdb.DuckDBPyConnection, duplicate_keys: dict[str, int],
                      fare_average: str = _V1_FARE_AVERAGE) -> list[dict[str, Any]]:
    """Compare observed fanout to a one-row-per-key reference without reading injector ground truth."""
    if not duplicate_keys:
        return []
    rows = con.execute(f"""WITH one_lookup AS (
        SELECT *, row_number() OVER (PARTITION BY lookup_zone ORDER BY Zone, Borough) AS rn FROM lookup
      ), clean_metrics AS (
        SELECT c.pickup_date, c.pickup_zone, count(*)::BIGINT AS trips,
          sum(c.fare_decimal)::DECIMAL(18,2) AS revenue,
          {fare_average} AS avg_fare
        FROM clean c JOIN one_lookup l ON c.pickup_zone=l.lookup_zone AND l.rn=1
        GROUP BY 1,2
      ), observed_metrics AS (
        SELECT pickup_date, pickup_zone, count(*)::BIGINT AS trips,
          sum(fare_decimal)::DECIMAL(18,2) AS revenue,
          {fare_average} AS avg_fare
        FROM diagnostic WHERE matched_key IS NOT NULL GROUP BY 1,2
      )
      SELECT coalesce(o.pickup_date,c.pickup_date), coalesce(o.pickup_zone,c.pickup_zone),
        coalesce(c.trips,0), coalesce(o.trips,0), coalesce(c.revenue,0), coalesce(o.revenue,0),
        coalesce(c.avg_fare,0), coalesce(o.avg_fare,0)
      FROM clean_metrics c FULL OUTER JOIN observed_metrics o USING(pickup_date,pickup_zone)
      WHERE c.trips IS DISTINCT FROM o.trips OR c.revenue IS DISTINCT FROM o.revenue
        OR c.avg_fare IS DISTINCT FROM o.avg_fare ORDER BY 1,2""").fetchall()
    return [{"pickup_date":str(r[0]),"pickup_zone":r[1],"expected_trip_count":r[2],"observed_trip_count":r[3],
             "trip_count_delta":r[3]-r[2],"expected_revenue":str(r[4]),"observed_revenue":str(r[5]),
             "revenue_delta":str(r[5]-r[4]),"expected_average_fare":str(r[6]),"observed_average_fare":str(r[7]),
             "average_fare_unchanged":r[6]==r[7]} for r in rows]


def inject_m1(lookup_path: Path, out_dir: Path, key: str) -> dict[str, Any]:
    rows = _read_lookup(lookup_path)
    matches = [r for r in rows if (r.get("LocationID") or "").strip() == str(key)]
    if len(matches) != 1:
        raise ValueError(f"Selected key must have exactly one original lookup row; found {len(matches)}")
    fault_id = "m1-" + uuid.uuid4().hex
    out_dir = out_dir / fault_id
    out_dir.mkdir(parents=True, exist_ok=False)
    corrupted = out_dir / "lookup_corrupted.csv"
    with corrupted.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader(); writer.writerows(rows + [matches[0].copy()])
    truth = {"fault_id": fault_id, "fault_type":"exact_duplicate_lookup_row", "target_transformation":"pickup_zone_lookup_join",
             "key": str(key), "original_multiplicity":1,"corrupted_multiplicity":2,"extra_copies":1}
    _write_json(out_dir / "ground_truth.private.json", truth)
    return {"fault_id": fault_id, "lookup": corrupted, "ground_truth": out_dir / "ground_truth.private.json"}


def evaluate(report_path: Path, truth_path: Path) -> dict[str, Any]:
    report = json.loads(report_path.read_text(encoding="utf8"))
    truth = json.loads(truth_path.read_text(encoding="utf8"))
    # Called only by evaluation; compiler run() accepts neither truth path nor truth object.
    evidence = report["evidence"]
    return {"fault_id_matches": report.get("fault_id") == truth["fault_id"],
            "key_matches": evidence.get("affected_key") == truth["key"],
            "invariant_detected": any(c["id"] == "lookup_non_null_unique" and not c["passed"] for c in report["checks"])}
