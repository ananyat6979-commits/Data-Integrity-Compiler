"""Measure compact development evidence and verify resumption on empty scratch."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter

from dic.pipeline import sha256


# These are engineering runs across source cohorts. The fault benchmark still
# uses January 2024 as the host for every mechanism.
PILOT_CASES = (
    ("2023-01", "duplicate-ingestion"),
    ("2024-01", "cleaning-fare-threshold"),
    ("2024-01", "aggregation-sum-to-mean"),
    ("2025-01", "duplicate-lookup"),
)
JOURNAL_NAME = "m2a-storage-pilot.jsonl"
SUMMARY_NAME = "m2a-storage-pilot.json"


def _run_case(repository: Path, workspace: Path, raw: Path, journal: Path,
              month: str, case: str) -> tuple[dict, float]:
    started = perf_counter()
    completed = subprocess.run([
        sys.executable, "-m", "experiments.m2a.run_development_case",
        "--repository", str(repository), "--workspace", str(workspace),
        "--source", str(raw / f"yellow_tripdata_{month}.parquet"),
        "--lookup", str(raw / "taxi_zone_lookup.csv"),
        "--case", case, "--severity", "low", "--seed", "11",
        "--ledger", str(journal), "--compact-evidence",
    ], cwd=repository, capture_output=True, text=True)
    if completed.returncode:
        raise RuntimeError(f"Storage pilot case {month}/{case} failed:\n{completed.stderr}")
    return json.loads(completed.stdout), round(perf_counter() - started, 6)


def run_pilot(repository: Path, scratch: Path, raw: Path, output: Path,
              prior: Path | None = None) -> dict:
    scratch.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    journal = output / JOURNAL_NAME
    summary = output / SUMMARY_NAME
    if journal.exists() or summary.exists():
        raise FileExistsError("Use a fresh output directory for each storage pilot invocation")
    if prior is not None:
        previous_journal = prior / JOURNAL_NAME
        previous_summary = json.loads((prior / SUMMARY_NAME).read_text(encoding="utf-8"))
        if sha256(previous_journal) != previous_summary["journal_sha256"]:
            raise ValueError("Prior journal does not match the recorded SHA-256")
        shutil.copyfile(previous_journal, journal)

    pilot_workspace = Path(tempfile.mkdtemp(prefix="dic-storage-pilot-", dir=scratch))
    scratch_free_before = shutil.disk_usage(pilot_workspace).free
    cases = []
    for month, case in PILOT_CASES:
        print(f"Running {month} {case}", file=sys.stderr, flush=True)
        workspace = pilot_workspace / f"{month}-{case}"
        result, elapsed = _run_case(repository, workspace, raw, journal, month, case)
        files = [path for path in workspace.rglob("*") if path.is_file()]
        cases.append({
            "month": month, "case": case, "elapsed_seconds": elapsed, "result": result,
            "scratch_file_count": len(files), "scratch_bytes": sum(path.stat().st_size for path in files),
        })

    journal_digest = sha256(journal)
    resume_workspace = pilot_workspace / "resume"
    for entry in cases:
        resumed, elapsed = _run_case(
            repository, resume_workspace, raw, journal, entry["month"], entry["case"]
        )
        if resumed != entry["result"] or any(resume_workspace.iterdir()):
            raise ValueError(f"Resume reran or changed {entry['month']}/{entry['case']}")
        entry["resume_seconds"] = elapsed
    if sha256(journal) != journal_digest:
        raise ValueError("Resume changed the persisted journal")
    if prior is not None and (any(entry["scratch_file_count"] for entry in cases)
                              or journal_digest != previous_summary["journal_sha256"]):
        raise ValueError("The prior bundle did not resume all pilot cases")

    record = {
        "pilot_version": 1, "resumed_prior_bundle": prior is not None,
        "journal_sha256": journal_digest, "journal_bytes": journal.stat().st_size,
        "scratch_free_before_bytes": scratch_free_before,
        "scratch_free_after_bytes": shutil.disk_usage(pilot_workspace).free,
        "scratch_resume_verified": True,
        "persisted_file_count": 1 + sum(path.is_file() for path in output.iterdir()),
        "cases": cases,
    }
    revision = repository / "SOURCE_REVISION.json"
    if revision.is_file():
        record["source_revision"] = json.loads(revision.read_text(encoding="utf-8"))
    temporary = pilot_workspace / SUMMARY_NAME
    temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(temporary, summary)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prior", type=Path)
    args = parser.parse_args()
    result = run_pilot(args.repository.resolve(), args.scratch.resolve(), args.raw.resolve(),
                       args.output.resolve(), args.prior.resolve() if args.prior else None)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
