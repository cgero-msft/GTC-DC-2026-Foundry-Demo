"""Fresh, read-only Windows adapter observations; disconnected is not disabled."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime


def read_adapters() -> dict:
    observation = {
        "observed_at": datetime.now(UTC).isoformat(),
        "sample_started_ns": time.perf_counter_ns(),
        "source": "windows-get-netadapter", "adapters": [], "ready": False,
    }
    shell = shutil.which("powershell.exe") if os.name == "nt" else None
    try:
        if not shell:
            observation["reason"] = "AC-8: Windows adapter enumeration unavailable."
            return observation
        script = (
            "$ErrorActionPreference='Stop';"
            "$rows=@(Get-NetAdapter -IncludeHidden -ErrorAction Stop);"
            "ConvertTo-Json -InputObject @($rows|ForEach-Object{"
            "@{status=[string]$_.Status;admin_status=[string]$_.AdminStatus;"
            "description=[string]$_.InterfaceDescription}}) -Compress"
        )
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=8,
        )
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or not 1 <= len(rows) <= 256:
            raise ValueError
        if not all(
            isinstance(row, dict) and isinstance(row.get("description"), str)
            and all(isinstance(row.get(key), str) and row[key] for key in ("status", "admin_status"))
            for row in rows
        ):
            raise ValueError
        observation["adapters"] = rows
        observation["ready"] = all(row["admin_status"].casefold() == "down" for row in rows)
        observation["reason"] = (
            "All enumerated adapters administratively down at this observation."
            if observation["ready"]
            else "AC-8: every adapter must be administratively down; no adapter is changed."
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        observation["reason"] = "AC-8: complete Windows adapter enumeration could not be verified."
    finally:
        observation["sample_completed_ns"] = time.perf_counter_ns()
    return observation
