"""Fresh attendee evaluation using the demonstrated, corrected precomputed format."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]


def canonicalize_capture(directory):
    from scripts import floor_evaluation as base
    from scripts.floor_evaluation_revision import revised_row

    prepared = base.read(directory / "preflight.json")
    receipt = base.read(directory / "capture-complete.json")
    data = directory / "captured-dataset.json"
    if base.digest(data) != receipt["dataset_sha256"]:
        raise ValueError("Captured dataset no longer matches its receipt.")
    _, cases, _ = base.configuration(Path(prepared["snapshot"]))
    by_id = {row["id"]: row for row in cases}
    original = base.read(data)
    expected = {(runtime, row["id"]) for runtime in ("laptop", "cloud") for row in cases}
    if len(original) != 30 or {(row["runtime"], row["case_id"]) for row in original} != expected:
        raise ValueError("All 30 unique captured cases are required before grading.")
    converted = [revised_row(row, by_id[row["case_id"]]) for row in original]
    for path in (data, directory / "capture-complete.json"):
        backup = path.with_name(path.stem + "-original" + path.suffix)
        if backup.exists():
            raise ValueError("An existing capture conversion is preserved; inspect it rather than repeating.")
    data.rename(directory / "captured-dataset-original.json")
    (directory / "capture-complete.json").rename(directory / "capture-complete-original.json")
    base.write(data, converted)
    base.write(directory / "capture-complete.json", {**receipt, "dataset_sha256": base.digest(data),
        "public_transport_format": "canonical-v2-before-first-grade", "original_capture_sha256": receipt["dataset_sha256"]})


def main(argv=None):
    from scripts import floor_evaluation as base
    from scripts.demo import environment_file, selected_cloud_context
    from scripts.floor_evaluation_revision import run_serial

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", help="Attendee azd environment; required for a fresh preflight/run.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="Capture 30 real answers and submit 120 judge decisions; incurs model costs.")
    modes.add_argument("--check-only", action="store_true", help="Default: verify existing deployment and evaluation access without inference.")
    modes.add_argument("--resume", type=Path, help="Finish a saved captured cohort; no new agent answers.")
    parser.add_argument("--wait-seconds", type=int, default=1800)
    parser.add_argument("--snapshot", type=Path, default=ROOT / ".runtime" / "snapshot")
    args = parser.parse_args(argv)
    if not 1 <= args.wait_seconds <= 7200:
        parser.error("--wait-seconds must be between 1 and 7200")
    try:
        if args.resume:
            directory = args.resume.resolve()
            if not directory.is_relative_to(ROOT / ".runtime"):
                raise ValueError("Resume only a cohort inside this repository's .runtime directory.")
        else:
            if not args.environment:
                parser.error("--environment is required for attendee-owned cloud access")
            directory = base.fresh_directory(ROOT / ".runtime" / "evaluations", "evaluation")
            snapshot = args.snapshot if args.snapshot.is_absolute() else ROOT / args.snapshot
            path = environment_file(args.environment)
            with selected_cloud_context(path):
                base.preflight(argparse.Namespace(snapshot=snapshot,
                    sdk_root=ROOT / ".runtime" / "sdk", project_env_file=path), directory)
            if not args.run:
                return 0
            captured = subprocess.run([sys.executable, "-B", "-m", "scripts.floor_evaluation", "--capture", str(directory)],
                cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "LOCAL_TELEMETRY_ENABLED": "0",
                               "APPLICATIONINSIGHTS_CONNECTION_STRING": ""}, check=False)
            if captured.returncode:
                raise RuntimeError("Answer capture stopped. Raw rows and owned cleanup are preserved; no grading or automatic re-ask.")
            canonicalize_capture(directory)
        run_serial(directory, args.wait_seconds)
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(json.dumps({"state": "incomplete", "error_type": type(error).__name__,
                          "detail": str(error), "directory": str(directory) if "directory" in locals() else None}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
