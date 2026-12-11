import hashlib
import json
import sys

import pytest

from experiments.m2a.development_ledger import canonical, execute_or_resume
from experiments.m2a import run_development_case as runner


def test_resume_reuses_intact_evidence_and_recovers_incomplete_tail(tmp_path):
    workspace = tmp_path / "attempts"
    journal = tmp_path / "ledger.jsonl"
    identity = {"case": "duplicate-ingestion", "source_sha256": "source-a"}
    attempts = []

    def run_case(attempt):
        attempts.append(attempt)
        evidence = attempt / "execution" / "report.json"
        evidence.parent.mkdir(parents=True)
        evidence.write_text('{"status":"passed"}', encoding="utf-8")
        private = attempt / "evaluator"
        private.mkdir()
        (private / "ground_truth.json").write_text("private", encoding="utf-8")
        return {"attempt_number": len(attempts)}

    assert execute_or_resume(workspace, journal, identity, run_case) == {"attempt_number": 1}
    complete = journal.read_bytes()
    assert "evaluator" not in json.loads(complete)["record"]["artifacts"]
    assert b"ground_truth" not in complete

    journal.write_bytes(complete + b'{"record":')
    assert execute_or_resume(workspace, journal, identity, run_case) == {"attempt_number": 1}
    assert journal.read_bytes() == complete

    (attempts[0] / "execution/report.json").write_text("tampered", encoding="utf-8")
    assert execute_or_resume(workspace, journal, identity, run_case) == {"attempt_number": 2}
    assert execute_or_resume(workspace, journal, {**identity, "source_sha256": "source-b"}, run_case) == {
        "attempt_number": 3
    }
    assert len(journal.read_bytes().splitlines()) == 3

    journal.write_bytes(b"damaged\n" + complete)
    with pytest.raises(ValueError, match="at byte 0"):
        execute_or_resume(workspace, journal, identity, run_case)


def test_failed_attempt_is_retried_without_recording_it(tmp_path):
    workspace = tmp_path / "attempts"
    journal = tmp_path / "ledger.jsonl"
    attempts = []

    def run_case(attempt):
        attempts.append(attempt)
        evidence = attempt / "execution" / "report.json"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("evidence", encoding="utf-8")
        if len(attempts) == 1:
            raise RuntimeError("interrupted")
        return {"done": True}

    with pytest.raises(RuntimeError, match="interrupted"):
        execute_or_resume(workspace, journal, {"case": "cleaning"}, run_case)
    assert journal.read_bytes() == b""
    assert execute_or_resume(workspace, journal, {"case": "cleaning"}, run_case) == {"done": True}
    assert attempts[0] != attempts[1]
    assert len(journal.read_bytes().splitlines()) == 1


def test_matrix_command_resumes_completed_entries_after_batch_failure(tmp_path, monkeypatch, capsys):
    workspace = tmp_path / "attempts"
    journal = tmp_path / "journal.jsonl"
    monkeypatch.setattr(sys, "argv", [
        "run_development_case", "--matrix", "--limit", "3", "--workspace", str(workspace),
        "--ledger", str(journal), "--source", str(tmp_path / "yellow_tripdata_2024-01.parquet"),
        "--lookup", str(tmp_path / "lookup.csv"), "--compact-evidence",
    ])
    attempted = []
    monkeypatch.setattr(runner, "_identity", lambda args: {"seed": args.seed, "case": args.case})

    def run_ingestion_case(repository, attempt, source, lookup, severity, seed):
        attempted.append(seed)
        if attempted == [11, 29]:
            raise RuntimeError("stopped between cases")
        run_id = f"{seed:032x}"
        failure_id = f"{seed + 100:032x}"
        root = attempt / "execution/data"
        documents = {
            f"runs/{run_id}/report.json": {"run_id": run_id},
            f"runs/{run_id}/manifest.json": {"run_id": run_id},
            f"failures/{failure_id}.json": {
                "failure_id": failure_id, "status": "failed", "current_run_id": run_id,
            },
            "published/CURRENT": {"run_id": run_id},
        }
        for name, document in documents.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(runner.development_ledger.canonical(document))
        result = {
            "seed": seed, "clean_run_id": run_id, "current_run_id": run_id,
            "failure_id": failure_id,
        }
        return result

    monkeypatch.setattr(runner, "run_ingestion_case", run_ingestion_case)
    with pytest.raises(RuntimeError, match="stopped between cases"):
        runner.main()
    monkeypatch.setattr(sys, "argv", [
        "run_development_case", "--matrix", "--limit", "3", "--workspace", str(tmp_path / "fresh-attempts"),
        "--ledger", str(journal), "--source", str(tmp_path / "yellow_tripdata_2024-01.parquet"),
        "--lookup", str(tmp_path / "lookup.csv"), "--compact-evidence",
    ])
    runner.main()
    result = json.loads(capsys.readouterr().out)
    assert result["planned_cases"] == 36
    assert attempted == [11, 29, 29, 47]
    assert [case["result"]["seed"] for case in result["cases"]] == [11, 29, 47]
    plan = runner.development_plan(json.loads(runner.fault_hooks.CATALOG_PATH.read_text(encoding="utf-8")))
    assert len({(case["case"], case["severity"], case["seed"]) for case in plan}) == 36
    assert {case["case"] for case in plan} == set(runner.DEVELOPMENT_CASES.values())


def test_compact_record_resumes_on_fresh_storage(tmp_path):
    original = tmp_path / "old-attempts"
    journal = tmp_path / "old.jsonl"
    identity = {"case": "duplicate-ingestion"}
    run_id, failure_id = "a" * 32, "b" * 32
    result = {"clean_run_id": run_id, "current_run_id": run_id, "failure_id": failure_id}
    docs = {
        f"runs/{run_id}/report.json": {"run_id": run_id},
        f"runs/{run_id}/manifest.json": {"run_id": run_id},
        f"failures/{failure_id}.json": {
            "status": "failed", "failure_id": failure_id, "current_run_id": run_id,
        },
        "published/CURRENT": {"run_id": run_id},
    }

    def run_case(attempt):
        for name, document in docs.items():
            path = attempt / "execution/data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(canonical(document))
        (attempt / "execution/data/raw.parquet").write_bytes(b"large artifact")
        return result

    assert execute_or_resume(original, journal, identity, run_case, compact=True) == result
    restored = tmp_path / "restored.jsonl"
    data = journal.read_bytes()
    restored.write_bytes(data)
    record = json.loads(data)["record"]
    assert record["version"] == 2
    assert len(record["witness"]) == 4
    assert "execution/data/raw.parquet" in record["artifacts"]
    assert b"large artifact" not in data

    def unexpected(_):
        pytest.fail("Compact resume unexpectedly reran the case")

    fresh = tmp_path / "fresh-attempts"
    assert execute_or_resume(fresh, restored, identity, unexpected, compact=True) == result
    assert list(fresh.iterdir()) == []
    assert restored.read_bytes() == data

    envelope = json.loads(data)
    envelope["record"]["witness"]["execution/data/published/CURRENT"] = "{}"
    envelope["sha256"] = hashlib.sha256(canonical(envelope["record"])).hexdigest()
    restored.write_bytes(canonical(envelope) + b"\n")
    assert execute_or_resume(fresh, restored, identity, run_case, compact=True) == result
    assert len(list(fresh.iterdir())) == 1
    assert len(restored.read_bytes().splitlines()) == 1

    tampered = original / record["attempt"] / "execution/data/raw.parquet"
    tampered.write_bytes(b"changed")
    assert execute_or_resume(original, journal, identity, run_case, compact=True) == result
    assert len(journal.read_bytes().splitlines()) == 2


@pytest.mark.parametrize("decision", ["published", "blocked"])
def test_compact_record_validates_observed_publication(tmp_path, decision):
    run_ids = {"clean": "c" * 32, "observed": "d" * 32}
    result = {
        "clean_run_id": run_ids["clean"],
        "observed_run_id": run_ids["observed"],
        "publication_decision": decision,
        "current_run_id": run_ids["observed"] if decision == "published" else run_ids["clean"],
    }
    workspace = tmp_path / "attempts"
    journal = tmp_path / "cases.jsonl"

    def run_case(attempt):
        execution = attempt / "execution/data"
        for name, run_id in run_ids.items():
            run_dir = execution / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            report = {"run_id": run_id}
            if name == "observed":
                report["publication"] = {"decision": decision}
            (run_dir / "report.json").write_bytes(canonical(report))
            (run_dir / "manifest.json").write_bytes(canonical({"run_id": run_id}))
        current = result["current_run_id"]
        pointer = execution / "published/CURRENT"
        pointer.parent.mkdir(parents=True)
        pointer.write_bytes(canonical({"run_id": current}))
        return result

    assert execute_or_resume(workspace, journal, {"case": decision}, run_case, compact=True) == result
    restored = tmp_path / "restored.jsonl"
    restored.write_bytes(journal.read_bytes())
    resumed = execute_or_resume(
        tmp_path / "fresh", restored, {"case": decision},
        lambda _: pytest.fail("A verified compact record should resume without rerunning"),
        compact=True,
    )
    assert resumed == result
