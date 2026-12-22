from __future__ import annotations

import json
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dic.pipeline import SourceAuditMismatch, run_in_process


def _deny_ground_truth(event: str, args: tuple[object, ...]) -> None:
    if event != "open" or not args:
        return
    path = str(args[0]).replace("\\", "/").lower()
    if any(part.startswith("ground_truth") for part in Path(path).parts):
        raise PermissionError(f"Detector attempted to open forbidden ground truth path: {path}")


def main() -> None:
    args = json.loads(sys.stdin.read())
    sys.addaudithook(_deny_ground_truth)
    root = Path(args["root"])
    run_id = uuid.uuid4().hex
    stage = root / "data" / "runs" / run_id
    try:
        result = run_in_process(Path(args["trips_path"]), Path(args["lookup_path"]), root,
                                args.get("fault_id"), Path(args["reference_lookup"]) if args.get("reference_lookup") else None,
                                args.get("test_failpoint"), args.get("contract_version", "v1"),
                                development_override=args.get("development_override"),
                                reference_aggregate=Path(args["reference_aggregate"])
                                if args.get("reference_aggregate") else None,
                                reference_assessment=Path(args["reference_assessment"])
                                if args.get("reference_assessment") else None,
                                reference_join=Path(args["reference_join"])
                                if args.get("reference_join") else None,
                                accept_schema_review=args.get("accept_schema_review", False), run_id=run_id)
    except Exception as exc:
        current = root / "data" / "published" / "CURRENT"
        selected = None
        if current.is_file():
            try:
                selected = json.loads(current.read_text(encoding="utf-8")).get("run_id")
            except (OSError, json.JSONDecodeError):
                pass
        # Only this run's own folder: another run may be writing next to it.
        staged = stage.is_dir() and run_id != selected
        failures = root / "data" / "failures"
        failures.mkdir(parents=True, exist_ok=True)
        record = {"failure_id": run_id, "run_id": run_id if staged else None,
                  "status": "failed",
                  "failed_at_utc": datetime.now(timezone.utc).isoformat(),
                  "error_type": type(exc).__name__, "error": str(exc),
                  "current_run_id": selected,
                  "staging_artifacts": [p.name for p in stage.iterdir()] if staged else []}
        if isinstance(exc, SourceAuditMismatch):
            record["source_audit_observations"] = exc.observations
        (failures / f"{run_id}.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
        if staged:
            shutil.rmtree(stage, ignore_errors=True)
        raise
    print(json.dumps(result, default=str))


if __name__ == "__main__":
    main()
