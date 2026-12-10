"""Resume development cases from a checksummed JSONL journal."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from dic.pipeline import sha256

_WITNESS_PATH = re.compile(
    r"execution/data/(?:runs/[0-9a-f]{32}/(?:report|manifest)\.json"
    r"|failures/[0-9a-f]{32}\.json|published/CURRENT)"
)


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


@contextmanager
def _writer_lock(path: Path):
    # The operating system releases the lock if a worker exits unexpectedly.
    with path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _load_records(stream, *, repair_tail: bool = True):
    stream.seek(0)
    while line := stream.readline():
        start = stream.tell() - len(line)
        try:
            if not line.endswith(b"\n"):
                raise ValueError("Incomplete record")
            envelope = json.loads(line)
            record = envelope["record"]
            if (
                envelope["sha256"] != hashlib.sha256(canonical(record)).hexdigest()
                or record["version"] not in (1, 2)
            ):
                raise ValueError("Record checksum or version mismatch")
            for name in ("identity", "attempt", "artifacts", "result"):
                if name not in record:
                    raise ValueError("Missing record field")
            if record["version"] == 2:
                _validate_witness(record)
        except (TypeError, KeyError, ValueError, UnicodeDecodeError) as exc:
            if not repair_tail or stream.read(1):
                raise ValueError(f"Invalid development record at byte {start}") from exc
            stream.truncate(start)
            stream.flush()
            os.fsync(stream.fileno())
            return
        yield record


def read_records(journal: Path) -> list[dict]:
    """Read a completed journal without modifying damaged or incomplete evidence."""
    with journal.open("rb") as stream:
        return list(_load_records(stream, repair_tail=False))


def _artifacts(attempt: Path) -> dict[str, str]:
    # Keep evidence under the execution root so the ledger never hashes a
    # private ground truth record.
    execution = attempt / "execution"
    if attempt.is_symlink() or execution.is_symlink():
        raise ValueError("Development evidence directory cannot be a symbolic link")
    paths = sorted(execution.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise ValueError("Development evidence cannot include symbolic links")
    return {
        path.relative_to(attempt).as_posix(): sha256(path)
        for path in paths if path.is_file()
    }


def _required_witnesses(result: dict) -> set[str]:
    required = {"execution/data/published/CURRENT"}
    run_ids = [result["clean_run_id"]]
    if result.get("kind") == "exact_control":
        if "observed_run_id" in result or "failure_id" in result:
            raise ValueError("An exact control witness must contain one verified run")
    elif "observed_run_id" in result:
        run_ids.append(result["observed_run_id"])
    elif "failure_id" in result:
        required.add(f'execution/data/failures/{result["failure_id"]}.json')
    else:
        raise ValueError("Compact evidence requires an observed run or failure")
    for run_id in run_ids:
        required.update(f"execution/data/runs/{run_id}/{name}.json" for name in ("report", "manifest"))
    if any(not _WITNESS_PATH.fullmatch(path) for path in required):
        raise ValueError("Invalid compact evidence path")
    return required


def _validate_witness(record: dict) -> None:
    result = record["result"]
    required = _required_witnesses(result)
    if set(record["witness"]) != required:
        raise ValueError("Compact evidence files do not match the case result")
    documents = {}
    for path, contents in record["witness"].items():
        if hashlib.sha256(contents.encode("utf-8")).hexdigest() != record["artifacts"][path]:
            raise ValueError(f"Compact evidence checksum differs for {path}")
        documents[path] = json.loads(contents)
    clean = result["clean_run_id"]
    run_ids = [clean]
    if "observed_run_id" in result:
        run_ids.append(result["observed_run_id"])
    for run_id in run_ids:
        for name in ("report", "manifest"):
            if documents[f"execution/data/runs/{run_id}/{name}.json"]["run_id"] != run_id:
                raise ValueError("Compact evidence run ID differs")
    expected_current = result.get("current_run_id")
    if "observed_run_id" in result:
        observed = result["observed_run_id"]
        report = documents[f"execution/data/runs/{observed}/report.json"]
        decision = report["publication"]["decision"]
        if decision != result["publication_decision"] or decision not in {"published", "blocked"}:
            raise ValueError("Compact evidence publication decision differs")
        expected_current = observed if decision == "published" else clean
        if result.get("current_run_id", expected_current) != expected_current:
            raise ValueError("Compact evidence result points at a different published run")
    elif result.get("kind") == "exact_control":
        report = documents[f"execution/data/runs/{clean}/report.json"]
        manifest = documents[f"execution/data/runs/{clean}/manifest.json"]
        verification = result["verification"]
        if (
            record["identity"]["kind"] != "exact_control"
            or verification["verification"] != "valid_independent_reconciliation"
            or verification["run_id"] != clean
            or verification["current_run_id"] != clean
            or verification["publication_decision"] != "published"
            or report["publication"]["decision"] != "published"
            or report["publication"]["pointer_after"] != clean
            or report["source_month"] != record["identity"]["month"]
            or report["contract_hash"] != record["identity"]["contract_sha256"]
            or manifest["contract_sha256"] != report["contract_hash"]
            or verification["contract_sha256"] != report["contract_hash"]
            or report["source_artifacts"]["trips_sha256"] != record["identity"]["source_sha256"]
            or report["source_artifacts"]["lookup_sha256"] != record["identity"]["lookup_sha256"]
            or manifest["inputs"]["trips_sha256"] != record["identity"]["source_sha256"]
            or manifest["inputs"]["lookup_sha256"] != record["identity"]["lookup_sha256"]
            or report["logical_output_hashes"] != manifest["logical_output_hashes"]
            or set(verification["stages"]) != set(report["logical_output_hashes"])
            or not all(stage["matches"] and stage["missing_rows"] == stage["unexpected_rows"] == 0
                       for stage in verification["stages"].values())
        ):
            raise ValueError("Exact control witness differs from the verified run")
        if expected_current != clean:
            raise ValueError("Exact control result did not select the verified run")
    else:
        failure = documents[f'execution/data/failures/{result["failure_id"]}.json']
        if failure["failure_id"] != result["failure_id"] or failure["status"] != "failed":
            raise ValueError("Compact evidence failure differs")
        if failure["current_run_id"] != clean or expected_current != clean:
            raise ValueError("Compact evidence failure changed the published run")
    if documents["execution/data/published/CURRENT"]["run_id"] != expected_current:
        raise ValueError("Compact evidence publication pointer differs")


def execute_or_resume(workspace: Path, journal: Path, identity: dict, run_case, *,
                      compact: bool = False) -> dict:
    workspace.mkdir(parents=True, exist_ok=True)
    journal.parent.mkdir(parents=True, exist_ok=True)
    with _writer_lock(journal.with_name(journal.name + ".lock")), journal.open("a+b") as stream:
        version = 2 if compact else 1
        candidates = [
            record for record in _load_records(stream)
            if record["identity"] == identity and record["version"] == version
        ]
        for record in reversed(candidates):
            name = record["attempt"]
            if len(name) != 32 or any(c not in "0123456789abcdef" for c in name):
                raise ValueError("Invalid attempt name in development journal")
            evidence = workspace / name
            if compact and not evidence.exists() and not evidence.is_symlink():
                return record["result"]
            if record["artifacts"] and _artifacts(evidence) == record["artifacts"]:
                return record["result"]

        attempt = workspace / uuid4().hex
        result = run_case(attempt)
        artifacts = _artifacts(attempt)
        if not artifacts:
            raise ValueError("Development case completed without persisted evidence")
        record = {
            "version": version,
            "identity": identity,
            "attempt": attempt.name,
            "artifacts": artifacts,
            "result": result,
        }
        if compact:
            record["witness"] = {
                path: (attempt / path).read_bytes().decode("utf-8")
                for path in sorted(_required_witnesses(result))
            }
            _validate_witness(record)
        line = canonical({"record": record, "sha256": hashlib.sha256(canonical(record)).hexdigest()})
        stream.seek(0, os.SEEK_END)
        stream.write(line + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
        return result
