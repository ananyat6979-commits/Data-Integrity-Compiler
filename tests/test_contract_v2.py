from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import duckdb
import polars as pl

import dic.pipeline as pipeline
from dic.pipeline import build_v2_source_provenance, load_contract, run
from experiments.m2a.compare_development_diagnosis import compare_development_diagnosis
from experiments.m2a.run_development_case import _identity, _prepare_execution, run_ingestion_case, run_lookup_case, run_stage_case
from experiments.m2a.development_ledger import execute_or_resume
from experiments.m2a.replay_development import replay_aggregation, replay_cleaning, replay_input, replay_join
from experiments.m2a.run_exact_controls import control_months, run_controls
from experiments.m2a.verify_exact_controls import verify_control_journal
from experiments.m2a.verify_v2_run import verify_v2_run


def test_lookup_key_reconciliation_checks_missing_and_incorrect_matches():
    with duckdb.connect() as con:
        con.execute("CREATE TABLE lookup (lookup_zone INTEGER)")
        con.execute("INSERT INTO lookup VALUES (1), (1), (2)")
        con.execute("CREATE TABLE clean (source_row_ordinal BIGINT, PULocationID INTEGER)")
        con.execute("INSERT INTO clean VALUES (0, 1), (1, 2), (2, 3)")
        con.execute("CREATE TABLE diagnostic (source_row_ordinal BIGINT, matched_key INTEGER)")
        con.execute("INSERT INTO diagnostic VALUES (0, 1), (0, 1), (1, 2), (2, NULL)")
        assert pipeline._count_wrong_lookup_matches(con, "PULocationID") == 0
        con.execute("UPDATE diagnostic SET matched_key = NULL WHERE source_row_ordinal = 1")
        con.execute("UPDATE diagnostic SET matched_key = 2 WHERE source_row_ordinal = 2")
        assert pipeline._count_wrong_lookup_matches(con, "PULocationID") == 2


ROOT = Path(__file__).parents[1]
V1_HASH = "947e696d07ed07482a9d542febf5a345693e5a1a29b4db5875dc0fbdeca3c953"


def test_v2_average_rounds_decimal_ties_exactly():
    with duckdb.connect() as con:
        result = con.execute(f"""
            SELECT {pipeline._V2_FARE_AVERAGE}
            FROM (
                SELECT CASE WHEN i = 0 THEN 19.22 ELSE 19.29 END::DECIMAL(18,2) AS fare_decimal
                FROM range(160) AS rows(i)
            ) fares
        """).fetchone()
    assert str(result[0]) == "19.289563"


@pytest.fixture
def v2_root(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "contracts", tmp_path / "contracts")
    audit = tmp_path / "experiments/m2a/audit"
    audit.mkdir(parents=True)
    shutil.copy2(ROOT / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json", audit)
    return tmp_path


def test_contract_version_defaults_to_pinned_v1_and_rejects_unknown_version():
    assert load_contract(ROOT)[2] == V1_HASH
    with pytest.raises(ValueError, match="Unsupported contract version"):
        load_contract(ROOT, version="v3")


def test_v2_contract_loads_and_hash_covers_yaml_and_schema(v2_root: Path):
    _, schema, original_hash = load_contract(v2_root, version="v2")
    assert schema["schema_contract"] == "tlc-yellow-v2-semantic"

    yaml_path = v2_root / "contracts/v2/pipeline.yaml"
    yaml_original = yaml_path.read_bytes()
    yaml_path.write_bytes(yaml_original + b"\n# hash input change\n")
    assert load_contract(v2_root, version="v2")[2] != original_hash
    yaml_path.write_bytes(yaml_original)

    schema_path = v2_root / "contracts/v2/tlc-yellow-v2.json"
    schema_original = schema_path.read_bytes()
    schema_doc = json.loads(schema_original)
    schema_doc["schema_contract"] += "-revision"
    schema_path.write_text(json.dumps(schema_doc), encoding="utf-8")
    assert load_contract(v2_root, version="v2")[2] != original_hash


def test_v2_contract_rejects_a_missing_or_modified_pinned_audit(v2_root: Path):
    audit_path = v2_root / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json"
    audit_bytes = audit_path.read_bytes()
    audit_path.write_bytes(audit_bytes + b" ")
    with pytest.raises(ValueError, match="audit SHA-256"):
        load_contract(v2_root, version="v2")
    audit_path.unlink()
    with pytest.raises(ValueError, match="existing file inside the repository"):
        load_contract(v2_root, version="v2")


def test_v2_audit_pin_is_stable_across_line_endings(v2_root: Path):
    audit_path = v2_root / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json"
    original = audit_path.read_bytes()
    lf = original.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    audit_path.write_bytes(lf)
    _, _, lf_contract_hash = load_contract(v2_root, version="v2")
    audit_path.write_bytes(lf.replace(b"\n", b"\r\n"))
    _, _, crlf_contract_hash = load_contract(v2_root, version="v2")
    assert crlf_contract_hash == lf_contract_hash


def test_v2_audit_hash_method_must_be_explicit_and_supported(v2_root: Path):
    yaml_path = v2_root / "contracts/v2/pipeline.yaml"
    original = yaml_path.read_text(encoding="utf-8")
    yaml_path.write_text(original.replace("sha256_method: utf8_lf_normalized", "sha256_method: raw_bytes"))
    with pytest.raises(ValueError, match="sha256_method is unsupported"):
        load_contract(v2_root, version="v2")
    yaml_path.write_text(original.replace("  sha256_method: utf8_lf_normalized\n", ""))
    with pytest.raises(ValueError, match="source_audit settings are incomplete"):
        load_contract(v2_root, version="v2")


@pytest.mark.parametrize(
    ("field", "replacement", "error"),
    [
        ("Airport_fee: [DOUBLE]", "Airport_fee: [VARCHAR]", "no physical type mapping"),
        ("airport_fee: Airport_fee", "airport_fee: missing_column", "does not map source column"),
    ],
)
def test_v2_contract_rejects_incomplete_or_invalid_normalization(
    v2_root: Path, field: str, replacement: str, error: str
):
    yaml_path = v2_root / "contracts/v2/pipeline.yaml"
    original = yaml_path.read_text(encoding="utf-8")
    yaml_path.write_text(original.replace(field, replacement), encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        load_contract(v2_root, version="v2")


def test_v2_source_provenance_captures_physical_and_semantic_schemas(
    v2_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = json.loads(
        (v2_root / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json").read_text()
    )
    entry = next(item for item in audit["months"] if item["month"] == "2022-01")
    cohort = next(item for item in audit["cohorts"] if item["cohort_id"] == entry["cohort_id"])
    source_path = tmp_path / entry["file"]
    source_path.write_bytes(b"fixture placeholder for audited parquet")
    resolved_source_path = source_path.resolve()
    real_sha256 = pipeline.sha256
    monkeypatch.setattr(
        pipeline,
        "sha256",
        lambda path: entry["sha256"] if Path(path) == resolved_source_path else real_sha256(path),
    )
    real_stat = Path.stat

    def stat_with_audited_size(path: Path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == resolved_source_path:
            return SimpleNamespace(st_size=entry["bytes"], st_mode=result.st_mode)
        return result

    monkeypatch.setattr(Path, "stat", stat_with_audited_size)
    provenance = build_v2_source_provenance(
        v2_root, source_path, "2022-01", cohort["columns"], entry["rows"]
    )
    assert provenance["source_month"] == "2022-01"
    assert provenance["source_rows"] == entry["rows"]
    assert provenance["audit"]["cohort_id"] == "C1"
    assert provenance["original_columns"] == cohort["columns"]
    airport = next(item for item in provenance["column_mapping"] if item["source_name"] == "airport_fee")
    assert airport["semantic_name"] == "Airport_fee"
    assert airport["source_type"] == airport["semantic_type"] == "DOUBLE"
    assert "D:\\" not in json.dumps(provenance)


def test_v2_source_provenance_rejects_mismatched_row_count(
    v2_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    audit = json.loads(
        (v2_root / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json").read_text()
    )
    entry = next(item for item in audit["months"] if item["month"] == "2022-01")
    cohort = next(item for item in audit["cohorts"] if item["cohort_id"] == entry["cohort_id"])
    source_path = tmp_path / entry["file"]
    source_path.write_bytes(b"fixture placeholder for audited parquet")
    resolved_source_path = source_path.resolve()
    real_sha256 = pipeline.sha256
    monkeypatch.setattr(
        pipeline,
        "sha256",
        lambda path: entry["sha256"] if Path(path) == resolved_source_path else real_sha256(path),
    )
    real_stat = Path.stat

    def stat_with_audited_size(path: Path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == resolved_source_path:
            return SimpleNamespace(st_size=entry["bytes"], st_mode=result.st_mode)
        return result

    monkeypatch.setattr(Path, "stat", stat_with_audited_size)
    with pytest.raises(ValueError, match="Source bytes, row count, or physical schema differ"):
        build_v2_source_provenance(
            v2_root, source_path, "2022-01", cohort["columns"], entry["rows"] - 1
        )


@pytest.mark.parametrize(
    ("month", "cohort_id"),
    [("2023-01", "C1"), ("2024-01", "C2"), ("2025-01", "C3")],
)
def test_v2_subprocess_run_rejects_far_out_rows_without_blocking(
    tmp_path: Path, month: str, cohort_id: str
):
    shutil.copytree(ROOT / "contracts", tmp_path / "contracts")
    audit = tmp_path / "experiments/m2a/audit"
    audit.mkdir(parents=True)
    shutil.copy2(ROOT / "experiments/m2a/audit/schema_audit_2022-01_2025-12.json", audit)
    trips = tmp_path / f"yellow_tripdata_{month}.parquet"
    audit_path = audit / "schema_audit_2022-01_2025-12.json"
    audit_doc = json.loads(audit_path.read_text(encoding="utf-8"))
    audit_record = next(item for item in audit_doc["months"] if item["month"] == month)
    assert audit_record["cohort_id"] == cohort_id
    cohort = next(item for item in audit_doc["cohorts"] if item["cohort_id"] == cohort_id)
    month_start = datetime.strptime(month + "-01", "%Y-%m-%d")
    lower = month_start - timedelta(days=1)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    upper = next_month + timedelta(days=1)
    pickup_times = [lower + timedelta(days=1) - timedelta(minutes=1), month_start,
                    upper - timedelta(minutes=1), upper]
    if month == "2024-01":
        pickup_times[0] = month_start + timedelta(hours=23, minutes=59)
    fixture_rows = [
        {"tpep_pickup_datetime": pickup_times[0].strftime("%Y-%m-%d %H:%M:%S"),
         "tpep_dropoff_datetime": (pickup_times[0] + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
         "PULocationID": 1, "DOLocationID": 2, "fare_amount": 10.0, "trip_distance": 2.0},
        {"tpep_pickup_datetime": pickup_times[1].strftime("%Y-%m-%d %H:%M:%S"),
         "tpep_dropoff_datetime": (pickup_times[1] + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
         "PULocationID": 1, "DOLocationID": 2, "fare_amount": 20.0, "trip_distance": 3.0},
        {"tpep_pickup_datetime": pickup_times[2].strftime("%Y-%m-%d %H:%M:%S"),
         "tpep_dropoff_datetime": (pickup_times[2] + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
         "PULocationID": 2, "DOLocationID": 1, "fare_amount": 5.0, "trip_distance": 1.0},
        {"tpep_pickup_datetime": pickup_times[3].strftime("%Y-%m-%d %H:%M:%S"),
         "tpep_dropoff_datetime": (pickup_times[3] + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
         "PULocationID": 2, "DOLocationID": 1, "fare_amount": 8.0, "trip_distance": 1.0},
    ]
    fixture_rows.extend([
        {**fixture_rows[1], "fare_amount": None},
        {**fixture_rows[1], "trip_distance": None},
    ])
    overrides = {
        "VendorID": 1, "passenger_count": 1.0, "RatecodeID": 1.0,
        "store_and_fwd_flag": "N", "payment_type": 1, "extra": 0.0, "mta_tax": 0.0,
        "tip_amount": 0.0, "tolls_amount": 0.0, "improvement_surcharge": 0.0,
        "total_amount": 0.0, "congestion_surcharge": 0.0, "airport_fee": 0.0,
    }

    def sql_value(value, data_type):
        if value is None:
            return f"CAST(NULL AS {data_type})"
        if data_type == "TIMESTAMP":
            return f"TIMESTAMP '{value}'"
        if data_type == "VARCHAR":
            return "'" + str(value).replace("'", "''") + "'"
        return f"CAST({value} AS {data_type})"

    select_rows = []
    for fixture_row in fixture_rows:
        values = {**overrides, **fixture_row}
        expressions = [
            f"{sql_value(values.get(column['name']), column['type'])} AS \"{column['name']}\""
            for column in cohort["columns"]
        ]
        select_rows.append("SELECT " + ", ".join(expressions))
    con = duckdb.connect()
    source_sql = " UNION ALL ".join(select_rows)
    target_sql = trips.as_posix().replace("'", "''")
    con.execute(f"COPY ({source_sql}) TO '{target_sql}' (FORMAT PARQUET)")
    con.close()
    audit_record["bytes"] = trips.stat().st_size
    audit_record["rows"] = len(fixture_rows)
    audit_record["sha256"] = pipeline.sha256(trips)
    audit_path.write_text(json.dumps(audit_doc, indent=2) + "\n", encoding="utf-8")
    yaml_path = tmp_path / "contracts/v2/pipeline.yaml"
    yaml_text = yaml_path.read_text(encoding="utf-8")
    yaml_text = re.sub(r"(?m)^  sha256: [a-f0-9]{64}$",
                       f"  sha256: {pipeline._normalized_json_sha256(audit_path)}", yaml_text, count=1)
    yaml_path.write_text(yaml_text, encoding="utf-8")
    lookup = tmp_path / "taxi_zone_lookup.csv"
    lookup.write_text(
        "LocationID,Borough,Zone,service_zone\n1,Manhattan,Alpha,Yellow\n2,Queens,Beta,Boro\n",
        encoding="utf-8",
    )
    report = run(trips, lookup, tmp_path, contract_version="v2")

    assert report["contract_version"] == 2
    assert report["source_month"] == month
    assert report["date_coverage"]["lower_bound_inclusive"] == lower.isoformat(sep=" ")
    assert report["date_coverage"]["upper_bound_exclusive"] == upper.isoformat(sep=" ")
    assert report["date_coverage"]["rejected_rows"] == 1
    assert report["date_coverage"]["alerts"] == 0
    assert report["cleaning"]["rejected_rows_by_rule"]["far_out_pickup"] == 1
    assert report["cleaning"]["rejected_rows_by_rule"]["nonnegative_fare"] == 1
    assert report["cleaning"]["rejected_rows_by_rule"]["positive_distance"] == 1
    assert report["cleaning"]["total_rejected_rows"] == 3
    assert report["row_counts"]["raw_trips"] == 6
    assert report["row_counts"]["clean_trips"] == 3
    assert report["outcome"] == "passed"
    assert report["publication"]["decision"] == "published"
    assert report["peak_memory"]["scope"] == "dedicated_experiment_process"
    assert report["source_provenance"]["source_rows"] == 6
    assert report["source_provenance"]["audit"]["cohort_id"] == cohort_id
    run_dir = tmp_path / "data/runs" / report["run_id"]
    verification = verify_v2_run(tmp_path, run_dir, trips, lookup)
    assert verification["verification"] == "valid_independent_reconciliation"
    assert all(result["matches"] for result in verification["stages"].values())

    if month == "2023-01":
        contract, _, _ = load_contract(tmp_path, version="v2")
        planned = control_months(contract)
        assert len(planned) == len(set(planned)) == 36
        assert (planned[0], planned[-1]) == ("2023-01", "2025-12")
        journal = tmp_path / "controls.jsonl"
        first = run_controls(tmp_path, tmp_path / "control-attempts", journal, trips.parent, lookup, [month])
        assert first["exact_controls_completed_in_selection"] == 1
        assert first["source_anomaly_classification"] == "requires_separate_review"
        assert first["controls"][0]["verification"] == "valid_independent_reconciliation"
        saved = journal.read_bytes()
        resumed_workspace = tmp_path / "new-control-attempts"
        resumed = run_controls(tmp_path, resumed_workspace, journal, trips.parent, lookup, [month])
        assert resumed == first
        assert journal.read_bytes() == saved
        assert not any(resumed_workspace.iterdir())
        witnesses = verify_control_journal(tmp_path, journal, [month])
        assert witnesses["verified_months"] == [month]
        assert not witnesses["full_inventory"] and not witnesses["raw_files_reopened"]
        with pytest.raises(ValueError, match="missing months"):
            verify_control_journal(tmp_path, journal)
        with pytest.raises(ValueError, match="Duplicate exact control"):
            journal.write_bytes(saved + saved)
            verify_control_journal(tmp_path, journal, [month])
        damaged = saved + b'{"record":'
        journal.write_bytes(damaged)
        with pytest.raises(ValueError, match="Invalid development record"):
            verify_control_journal(tmp_path, journal, [month])
        assert journal.read_bytes() == damaged

    if month == "2024-01":
        workspace = tmp_path / "lookup-case"
        original_pointer = tmp_path / "data/published/CURRENT"
        original = original_pointer.read_bytes()
        wrong_key = run(trips, lookup, tmp_path, contract_version="v2",
                        _development_override={"stage": "join", "selected": [0]})
        check = next(item for item in wrong_key["checks"] if item["id"] == "declared_join_key_matches")
        assert not check["passed"]
        assert wrong_key["row_counts"]["diagnostic_left_join"] == report["row_counts"]["diagnostic_left_join"]
        assert wrong_key["publication"]["decision"] == "blocked"
        assert original_pointer.read_bytes() == original
        joined = replay_join(
            tmp_path, tmp_path / "replaced-join", source=trips, lookup=lookup,
            reference_root=tmp_path, reference_run=run_dir,
            observed_run=tmp_path / "data/runs" / wrong_key["run_id"],
        )
        assert all(count == 0 for count in joined.residual.values())
        assert original_pointer.read_bytes() == original

        wrong_date = run(trips, lookup, tmp_path, contract_version="v2",
                         _development_override={"stage": "aggregation_grouping", "selected": [2]})
        check = next(item for item in wrong_date["checks"] if item["id"] == "aggregate_reconciliation")
        assert not check["passed"] and check["mismatched_groups"] == 2
        assert wrong_date["publication"]["decision"] == "blocked"
        wrong_date_dir = tmp_path / "data/runs" / wrong_date["run_id"]
        metrics = pl.read_parquet(wrong_date_dir / "daily_zone_metrics.parquet")
        assert metrics.select("pickup_date", "pickup_zone", "trip_count", "revenue").rows() == [
            (month_start.date(), 1, 2, Decimal("30.00")),
            (upper.date(), 2, 1, Decimal("5.00")),
        ]
        regrouped = replay_aggregation(
            tmp_path, tmp_path / "replaced-grouping", source=trips, lookup=lookup,
            reference_root=tmp_path, reference_run=run_dir, observed_run=wrong_date_dir,
        )
        assert all(count == 0 for count in regrouped.residual.values())
        assert original_pointer.read_bytes() == original

        shifted_root = _prepare_execution(tmp_path, tmp_path / "shifted-pickup")
        shifted = run(trips, lookup, shifted_root, contract_version="v2",
                      _development_override={"stage": "cleaning_timestamp", "selected": [0],
                                             "offset_minutes": 15})
        assert shifted["row_counts"]["clean_trips"] == report["row_counts"]["clean_trips"]
        shifted_dir = shifted_root / "data/runs" / shifted["run_id"]
        shifted_rows = pl.read_parquet(shifted_dir / "clean_trips.parquet")
        assert shifted_rows.filter(pl.col("source_row_ordinal") == 0)["pickup_date"].item() == (
            month_start + timedelta(days=1)
        ).date()
        corrected_pickup = replay_cleaning(
            tmp_path, tmp_path / "replaced-pickup", source=trips, lookup=lookup,
            reference_root=tmp_path, reference_run=run_dir, observed_run=shifted_dir,
        )
        assert all(count == 0 for count in corrected_pickup.residual.values())
        assert original_pointer.read_bytes() == original

        reduced_input = tmp_path / "removed-source" / trips.name
        reduced_input.parent.mkdir()
        with duckdb.connect() as con:
            con.sql("""SELECT * EXCLUDE (file_row_number)
                FROM read_parquet(?, file_row_number=true)
                WHERE file_row_number <> 1 ORDER BY file_row_number""",
                    params=[str(trips)]).write_parquet(str(reduced_input))
        original_rows = pl.read_parquet(trips)
        assert pl.read_parquet(reduced_input).cast(original_rows.schema).equals(original_rows[[0, 2, 3, 4, 5]])
        failures = tmp_path / "data/failures"
        previous_failures = set(failures.glob("*.json"))
        with pytest.raises(RuntimeError):
            run(reduced_input, lookup, tmp_path, contract_version="v2")
        (missing_rows_failure,) = set(failures.glob("*.json")) - previous_failures
        failure = json.loads(missing_rows_failure.read_text(encoding="utf-8"))
        assert failure["error_type"] == "SourceAuditMismatch"
        assert failure["source_audit_observations"] == {
            "expected_rows": 6, "observed_rows": 5, "schema_matches": True, "content_matches": False,
        }
        restored_input = replay_input(
            tmp_path, tmp_path / "replaced-missing-input", stage="ingestion",
            source=reduced_input, lookup=lookup, trusted_source=trips, trusted_lookup=lookup,
            reference_root=tmp_path, reference_run=run_dir,
        )
        assert all(count == 0 for count in restored_input.residual.values())
        assert original_pointer.read_bytes() == original

        result = run_lookup_case(tmp_path, workspace, trips, lookup, "medium", 11)
        assert result["publication_decision"] == "blocked"
        assert result["current_run_id"] == result["clean_run_id"]
        truth = json.loads((workspace / "evaluator/ground_truth.lookup.json").read_text())
        expected = {1: (4, "60.00", 1), 2: (2, "10.00", 1)}
        rows, revenue, groups = expected[truth["selected_keys"][0]]
        assert (result["row_inflation"], result["revenue_delta"], result["affected_groups"]) == (
            rows, revenue, groups
        )
        isolated = workspace / "execution"
        observed_path = isolated / "data/runs" / result["observed_run_id"] / "report.json"
        observed_report = json.loads(observed_path.read_text())
        assert observed_report["fault_id"] is None
        assert observed_report["checks"][0]["id"] == "lookup_non_null_unique"
        assert observed_report["checks"][0]["passed"] is False
        assert list(isolated.rglob("ground_truth*")) == []
        assert original_pointer.read_bytes() == original
        previous = (isolated / "data/published/CURRENT").read_bytes()
        restored_lookup = replay_input(
            tmp_path, tmp_path / "replaced-lookup", stage="join",
            source=trips, lookup=isolated / "observed_lookup.csv",
            trusted_source=trips, trusted_lookup=lookup, reference_root=isolated,
            reference_run=isolated / "data/runs" / result["clean_run_id"],
        )
        assert all(count == 0 for count in restored_lookup.residual.values())
        assert (isolated / "data/published/CURRENT").read_bytes() == previous
        with pytest.raises(FileExistsError):
            run_lookup_case(tmp_path, workspace, trips, lookup, "medium", 11)

        attempts = tmp_path / "ingestion-attempts"
        journal = tmp_path / "ingestion.jsonl"
        identity = _identity(SimpleNamespace(repository=tmp_path, case="duplicate-ingestion",
                                            severity="low", seed=11, source=trips, lookup=lookup))
        rejected = execute_or_resume(
            attempts, journal, identity,
            lambda attempt: run_ingestion_case(tmp_path, attempt, trips, lookup, "low", 11),
            compact=True,
        )
        ingestion = next(attempts.iterdir())
        restored = tmp_path / "restored.jsonl"
        shutil.copyfile(journal, restored)
        reused = execute_or_resume(
            tmp_path / "fresh-scratch", restored, identity,
            lambda _: pytest.fail("A compact record should resume without worker execution"),
            compact=True,
        )
        assert reused == rejected
        assert rejected["outcome"] == "rejected_at_source_audit"
        assert rejected["appended_rows"] == 1
        assert rejected["current_run_id"] == rejected["clean_run_id"]
        intake = ingestion / "execution"
        failure = intake / "data/failures" / (rejected["failure_id"] + ".json")
        failure_report = json.loads(failure.read_text(encoding="utf-8"))
        assert failure_report["error_type"] == "SourceAuditMismatch"
        assert failure_report["source_audit_observations"] == {
            "expected_rows": 6, "observed_rows": 7, "schema_matches": True, "content_matches": False,
        }
        intake_current = intake / "data/published/CURRENT"
        before_replay = intake_current.read_bytes()
        replay_scratch = tmp_path / "replay-scratch"
        replay_scratch.mkdir()
        comparison = compare_development_diagnosis(
            journal, retained=attempts, trusted_raw=tmp_path, scratch_dir=replay_scratch,
        )
        assert not list(replay_scratch.iterdir())
        assert comparison["alerted_cases"] == 1
        observed_diagnoses = comparison["development_diagnosis"][0]["diagnoses"]
        assert observed_diagnoses["observed_divergence"]["top_stage"] == "ingestion"
        replay = observed_diagnoses["counterfactual_replay"]
        assert replay["status"] == "resolved" and replay["top_stage"] == "ingestion"
        assert all(count == 0 for count in replay["attempts"][0]["residual"].values())
        assert replay["attempts"][0]["peak_memory"]["scope"] == "dedicated_experiment_process"
        assert intake_current.read_bytes() == before_replay
        assert list(intake.rglob("ground_truth*")) == []
        assert (ingestion / "evaluator/ground_truth.ingestion.json").is_file()
        assert original_pointer.read_bytes() == original

        for fault_id in ("cleaning_fare_threshold", "aggregation_sum_to_mean"):
            stage_workspace = tmp_path / fault_id
            stage_result = run_stage_case(
                tmp_path, stage_workspace, trips, lookup, "high", 11, fault_id=fault_id
            )
            assert stage_result["publication_decision"] == "blocked"
            assert stage_result["current_run_id"] == stage_result["clean_run_id"]
            failed_checks = {
                check["id"] for check in stage_result["integrity_checks"] if not check["passed"]
            }
            if fault_id == "aggregation_sum_to_mean":
                assert failed_checks == {"aggregate_reconciliation"}
                assert stage_result["removed_clean_rows"] == 0
                assert stage_result["revenue_delta"] == "-15.00"
                stage_root = stage_workspace / "execution"
                repairs = stage_root / "data/runs"
                replay = replay_aggregation(
                    tmp_path, tmp_path / "replaced-aggregation", source=trips, lookup=lookup,
                    reference_root=stage_root, reference_run=repairs / stage_result["clean_run_id"],
                    observed_run=repairs / stage_result["observed_run_id"],
                )
                assert all(count == 0 for count in replay.residual.values())
            else:
                assert failed_checks == {"cleaning_retention_completeness"}
                assert stage_result["removed_clean_rows"] > 0
                assert Decimal(stage_result["revenue_delta"]) < 0
                stage_root = stage_workspace / "execution"
                repairs = stage_root / "data/runs"
                replay = replay_cleaning(
                    tmp_path, tmp_path / "replaced-cleaning", source=trips, lookup=lookup,
                    reference_root=stage_root, reference_run=repairs / stage_result["clean_run_id"],
                    observed_run=repairs / stage_result["observed_run_id"],
                )
                assert all(count == 0 for count in replay.residual.values())
                replay_root = tmp_path / "replaced-cleaning" / "execution"
                pointer = replay_root / "data/published/CURRENT"
                saved_pointer = pointer.read_bytes()
                incomplete = replay_root / "incomplete_assessment.parquet"
                pl.read_parquet(replay_root / "reference_assessment.parquet").head(1).write_parquet(incomplete)
                with pytest.raises(RuntimeError, match="must cover each input ordinal exactly once"):
                    run(trips, lookup, replay_root, contract_version="v2", _reference_assessment=incomplete)
                assert pointer.read_bytes() == saved_pointer
            assert list((stage_workspace / "execution").rglob("ground_truth*")) == []
            assert (stage_workspace / "evaluator/ground_truth.stage.json").is_file()
        assert original_pointer.read_bytes() == original

    lookup.write_text(
        "LocationID,Borough,Zone,service_zone\n1,Manhattan,Alpha,Yellow\n"
        "1,Manhattan,Alpha,Yellow\n2,Queens,Beta,Boro\n",
        encoding="utf-8",
    )
    blocked_report = run(trips, lookup, tmp_path, contract_version="v2")
    assert blocked_report["outcome"] == "blocked"
    checks = {check["id"]: check for check in blocked_report["checks"]}
    assert checks["lookup_non_null_unique"]["passed"] is False
    assert checks["declared_join_key_matches"]["passed"] is True
    assert checks["aggregate_reconciliation"]["passed"] is True
    assert blocked_report["publication"]["pointer_before"] == report["run_id"]
    assert blocked_report["publication"]["pointer_after"] == report["run_id"]
    blocked_dir = tmp_path / "data/runs" / blocked_report["run_id"]
    blocked_verification = verify_v2_run(tmp_path, blocked_dir, trips, lookup)
    assert blocked_verification["verification"] == "valid_independent_reconciliation"
    assert blocked_verification["publication_decision"] == "blocked"
    assert blocked_verification["current_run_id"] == report["run_id"]

    metrics_path = blocked_dir / "daily_zone_metrics.parquet"
    metrics = pl.read_parquet(metrics_path)
    metrics.with_columns((pl.col("trip_count") + 1).alias("trip_count")).write_parquet(metrics_path)
    with pytest.raises(ValueError, match="Independent daily_zone_metrics reconciliation failed"):
        verify_v2_run(tmp_path, blocked_dir, trips, lookup)
