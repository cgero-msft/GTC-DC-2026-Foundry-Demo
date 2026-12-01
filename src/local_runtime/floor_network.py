"""V33 floor connectivity observations; no adapter or authentication changes."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import UTC, datetime

RULE = "physical-link-and-ingestion-probe"


def physical_adapters() -> dict:
    shell = shutil.which("powershell.exe") if os.name == "nt" else None
    if not shell:
        return {"complete": False, "adapters": [], "error_type": "WindowsAdapterReaderUnavailable"}
    script = (
        "$ErrorActionPreference='Stop';"
        "$rows=@(Get-NetAdapter -Physical -IncludeHidden -ErrorAction Stop);"
        "ConvertTo-Json -InputObject @($rows|ForEach-Object{"
        "@{status=[string]$_.Status;admin_status=[string]$_.AdminStatus;"
        "description=[string]$_.InterfaceDescription}}) -Compress"
    )
    try:
        result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                                check=True, capture_output=True, text=True, encoding="utf-8", timeout=8)
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) > 256 or any(
            not isinstance(row, dict) or not isinstance(row.get("status"), str)
            or not row["status"] or not isinstance(row.get("admin_status"), str)
            for row in rows
        ):
            raise ValueError("Invalid physical adapter observation")
        return {"complete": True, "adapters": rows}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"complete": False, "adapters": [], "error_type": type(error).__name__}


def probe_ingestion(host: str, *, timeout: float = 3.0) -> dict:
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        return {"connected": None, "failure_kind": "MissingOrInvalidTarget"}
    resolved: queue.Queue = queue.Queue(maxsize=1)

    def resolve():
        try:
            resolved.put((socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM), None))
        except OSError as error:
            resolved.put((None, type(error).__name__))

    threading.Thread(target=resolve, daemon=True, name="floor-dns-observation").start()
    try:
        addresses, error = resolved.get(timeout=timeout)
    except queue.Empty:
        return {"connected": False, "failure_kind": "DNSLookupTimeout", "payload_sent": False}
    if error:
        return {"connected": False, "failure_kind": "DNSLookupFailed", "error_type": error,
                "payload_sent": False}
    deadline = time.monotonic() + timeout
    failure = "NoResolvedAddress"
    for family, kind, protocol, _, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with socket.socket(family, kind, protocol) as connection:
                connection.settimeout(min(remaining, 1.0))
                connection.connect(address)
            return {"connected": True, "failure_kind": None, "payload_sent": False}
        except OSError as error:
            failure = type(error).__name__
    return {"connected": False, "failure_kind": "TCPConnectFailed", "error_type": failure,
            "payload_sent": False}


def classify_network(physical: dict, probe: dict) -> tuple[str, str]:
    if probe.get("connected") is True:
        return "ONLINE", "The configured ingestion host accepted a TCP connection; no HTTP payload was sent."
    if physical.get("complete") is not True or probe.get("connected") is not False:
        return "UNKNOWN", "A physical-link or ingestion connection observation is unavailable."
    if any(row["status"].casefold() == "up" for row in physical["adapters"]):
        return "UNKNOWN", "A physical adapter reports link up, but the ingestion connection failed."
    return "OFFLINE", "No physical adapter reports link up and the ingestion DNS/TCP attempt failed."


def read_floor_network(ingestion_host: str | None) -> dict:
    started = time.perf_counter_ns()
    physical = physical_adapters()
    probe = probe_ingestion(ingestion_host) if ingestion_host else {
        "connected": None, "failure_kind": "TargetNotConfigured", "payload_sent": False,
    }
    state, reason = classify_network(physical, probe)
    return {"rule": RULE, "observed_at": datetime.now(UTC).isoformat(),
            "sample_started_ns": started, "sample_completed_ns": time.perf_counter_ns(),
            "physical": physical, "probe": probe, "state": state, "reason": reason,
            "verified": state != "UNKNOWN", "ready": state == "OFFLINE",
            "target_sha256": hashlib.sha256(ingestion_host.encode()).hexdigest() if ingestion_host else None,
            "administrative_state_gated": False, "adapters_changed": False}


def offline_pair(before: dict, after: dict) -> tuple[bool, bool]:
    known = all(row.get("rule") == RULE and row.get("verified") is True for row in (before, after))
    same_target = bool(before.get("target_sha256")) and before.get("target_sha256") == after.get("target_sha256")
    return known and same_target, known and same_target and all(
        row.get("state") == "OFFLINE" for row in (before, after)
    )
