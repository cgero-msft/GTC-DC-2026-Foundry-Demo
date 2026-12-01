"""Short Windows SDK cache paths and a real, non-telemetry persistence probe."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .model_manager import LocalRuntimeError, safe_output_path


class TelemetryStorageError(RuntimeError):
    pass


def prepare_telemetry_storage(project: Path, cache_directory: Path | None = None) -> dict:
    from azure.monitor.opentelemetry.exporter import _storage

    try:
        cache = safe_output_path(cache_directory or project / ".runtime" / "t" / uuid4().hex[:8] / "cache")
        if cache.name != "cache":
            raise TelemetryStorageError("The SDK cache location must end in cache.")
        cache.mkdir(parents=True, exist_ok=True)
        probe = cache.parent / "probe"
        probe.mkdir(exist_ok=True)
        name = f"{_storage._fmt(_storage._now())}-{uuid4().hex[:8]}.blob"
        blob = _storage.LocalFileBlob(str(probe / name))
        result = blob.put([{"purpose": "SDK persistence probe only; never export", "synthetic": True}], lease_period=60)
    except (OSError, LocalRuntimeError) as error:
        raise TelemetryStorageError(f"Local cache preparation failed ({type(error).__name__}); no offline proof should start.") from None
    if result != _storage.StorageExportResult.LOCAL_FILE_BLOB_SUCCESS:
        raise TelemetryStorageError("SDK cache write/lease rename failed. No model should start; use a shorter writable OUTPUTS cache path.")
    proof = {"schema_version": 1, "cache_directory": str(cache), "cache_path_characters": len(str(cache)),
             "probe_file": blob.fullpath, "sdk_leased_path_characters": len(blob.fullpath),
             "cache_persistence_verified": True, "probe_excluded_from_export_cache": True,
             "checked_at": datetime.now(UTC).isoformat()}
    with (probe / f"persistence-{uuid4().hex}.json").open("x", encoding="utf-8") as stream:
        json.dump(proof, stream, indent=2)
    return proof


def write_telemetry_location(evidence: Path, proof: dict) -> None:
    value = {**proof, "ledger_file": str(evidence / "span-ledger.jsonl")}
    with (evidence / "telemetry-location.json").open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)


def resolve_telemetry_cache(evidence: Path) -> Path:
    path = evidence / "telemetry-location.json"
    if not path.exists():
        return evidence / "cache"
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("schema_version") != 1 or not isinstance(value.get("cache_directory"), str):
        raise TelemetryStorageError("Invalid telemetry location manifest; do not infer cache counts.")
    return safe_output_path(value["cache_directory"])
