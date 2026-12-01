"""Read-only Windows memory observations; unknown counters never pass SC-4."""

from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime

GIB = 1024**3
LIGHTNING_GPU_TOTAL_BYTES = 28 * GIB
LIGHTNING_GPU_FREE_BYTES = 22 * GIB
LIGHTNING_WINDOWS_AVAILABLE_BYTES = 6144 * 1024**2
LIGHTNING_PROJECTED_COMMIT_BYTES = 21 * GIB
SHARED_TOLERANCE_BYTES = 64_000_000  # Literal decimal 64 MB, not 64 MiB.
V15_MEASUREMENT_PROFILE = "supervisor-v15-lightning-no-mmap-measurement"
V15_WINDOWS_PRESTART_BYTES = 4096 * 1024**2
V15_WINDOWS_SAFETY_BYTES = 2048 * 1024**2
_MEMORY_FIELDS = (
    "windows_available_bytes", "committed_bytes", "commit_limit_bytes", "gpu_total_bytes",
    "gpu_free_bytes", "gpu_dedicated_usage_bytes", "gpu_shared_usage_bytes",
)
_PROCESS_CLASS = "Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory"


def _command(arguments: list[str], timeout: float = 5) -> str:
    result = subprocess.run(
        arguments, capture_output=True, text=True, timeout=timeout, check=True,
        encoding="utf-8", errors="replace",
    )
    return result.stdout


def _nvidia_luids() -> list[str]:
    """Identify NVIDIA graphics adapters through DXGI, not the NPU's counters."""
    from ctypes import wintypes as w
    from uuid import UUID

    class Luid(ctypes.Structure):
        _fields_ = [("LowPart", w.DWORD), ("HighPart", w.LONG)]

    class Description(ctypes.Structure):
        _fields_ = [
            ("Description", w.WCHAR * 128), ("VendorId", w.UINT), ("DeviceId", w.UINT),
            ("SubSysId", w.UINT), ("Revision", w.UINT),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t), ("AdapterLuid", Luid), ("Flags", w.UINT),
        ]

    def call(pointer, index, result, *types):
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *types)(table[index])

    factory = ctypes.c_void_p()
    identifier = (ctypes.c_ubyte * 16).from_buffer_copy(
        UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le
    )
    create = ctypes.WinDLL("dxgi").CreateDXGIFactory1
    create.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    create.restype = w.LONG
    if create(ctypes.byref(identifier), ctypes.byref(factory)) != 0:
        raise OSError("DXGI adapter identity unavailable")
    luids = []
    try:
        for index in range(32):
            adapter = ctypes.c_void_p()
            status = call(factory, 12, w.LONG, w.UINT, ctypes.POINTER(ctypes.c_void_p))(
                factory, index, ctypes.byref(adapter)
            )
            if status != 0:
                break
            try:
                description = Description()
                if call(adapter, 10, w.LONG, ctypes.POINTER(Description))(
                    adapter, ctypes.byref(description)
                ) != 0:
                    raise OSError("DXGI adapter description unavailable")
                if description.VendorId == 0x10DE and "NPU" not in description.Description.upper():
                    luid = description.AdapterLuid
                    luids.append(
                        f"luid_0x{luid.HighPart & 0xFFFFFFFF:08X}_0x{luid.LowPart:08X}_phys_0"
                    )
            finally:
                call(adapter, 2, w.ULONG)(adapter)
    finally:
        call(factory, 2, w.ULONG)(factory)
    if not luids:
        raise OSError("NVIDIA graphics adapter must be identifiable")
    return luids


def _validate_pid(pid: int | None) -> None:
    if pid is not None and (type(pid) is not int or not 0 < pid <= 0xFFFFFFFF):
        raise ValueError("pid must be a positive Windows process integer, not bool")


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _counter_error(reading, stage, error, output=None):
    details = {"stage": stage, "error_type": type(error).__name__, "message": str(error)}
    for key in ("stdout", "stderr"):
        value = getattr(error, key, None)
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        if value is not None:
            details[key] = str(value)
    if output is not None and "stdout" not in details:
        details["stdout"] = output
    reading.setdefault("counter_errors", []).append(details)


def _empty_reading(pid):
    _validate_pid(pid)
    return {
        "observed_at": datetime.now(UTC).isoformat(),
        "windows_available_bytes": None, "committed_bytes": None, "commit_limit_bytes": None,
        "gpu_total_bytes": None, "gpu_free_bytes": None,
        "gpu_dedicated_usage_bytes": None, "gpu_shared_usage_bytes": None,
        "adapter": None, "errors": [], "gpu_process_shared_usage_bytes": None,
        "process_counter_available": False, "process_counter_pid": pid,
        "process_counter_adapter": None, "process_counter_path": None,
        "process_counter_unavailable_reason": (
            "No owned process PID was supplied" if pid is None
            else "Windows GPU Process Memory counter has not been measured"
        ),
    }


def _windows_performance_memory():
    from ctypes import wintypes as w

    class PerformanceInformation(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), *[(name, ctypes.c_size_t) for name in (
            "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable",
            "SystemCache", "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize",
        )], ("HandleCount", w.DWORD), ("ProcessCount", w.DWORD), ("ThreadCount", w.DWORD)]

    value = PerformanceInformation()
    value.cb = ctypes.sizeof(value)
    query = ctypes.WinDLL("psapi", use_last_error=True).GetPerformanceInfo
    query.argtypes = [ctypes.POINTER(PerformanceInformation), w.DWORD]
    query.restype = w.BOOL
    if not query(ctypes.byref(value), value.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    if not value.PageSize or not value.CommitLimit:
        raise ValueError("Windows performance memory returned an invalid page size or commit limit")
    return {"committed_bytes": value.CommitTotal * value.PageSize,
            "commit_limit_bytes": value.CommitLimit * value.PageSize,
            "windows_available_bytes": value.PhysicalAvailable * value.PageSize}


def _nvidia_capacity():
    executable = shutil.which("nvidia-smi.exe")
    if not executable:
        raise OSError("NVIDIA memory observer is unavailable")
    rows = _command([executable, "--query-gpu=name,memory.total,memory.free",
                     "--format=csv,noheader,nounits"]).splitlines()
    graphics = [row.split(",") for row in rows if "NPU" not in row.upper()]
    if len(graphics) != 1 or len(graphics[0]) != 3:
        raise ValueError("Expected one NVIDIA graphics memory observation")
    _, total, free = graphics[0]
    if not re.fullmatch(r"\s*\d+\s*", total) or not re.fullmatch(r"\s*\d+\s*", free):
        raise ValueError("NVIDIA memory observation is not numeric")
    return {"gpu_total_bytes": int(total) * 1024**2, "gpu_free_bytes": int(free) * 1024**2}


def read_floor_memory(*, pid: int | None = None) -> dict:
    """Actual critical measurements; optional GPU CIM diagnostics cannot erase them."""
    reading = _empty_reading(pid)
    reading.update(memory_source="GetPerformanceInfo", gpu_free_source="nvidia-smi",
                   diagnostics_scope="critical_floor_only",
                   process_counter_unavailable_reason="Optional GPU process diagnostics are not on the floor safety path")
    if os.name != "nt":
        reading["errors"].append("Windows native memory counters unavailable")
        return reading
    try:
        reading.update(_windows_performance_memory())
    except (OSError, ValueError, TypeError) as error:
        reading["errors"].append("Actual Windows performance memory reading unavailable")
        _counter_error(reading, "windows_performance_memory", error)
    try:
        reading.update(_nvidia_capacity())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reading["errors"].append("NVIDIA dedicated memory capacity/free reading unavailable")
        _counter_error(reading, "nvidia_capacity_free", error)
    return reading


def read_memory(*, pid: int | None = None) -> dict:
    """Keep adapter usage diagnostic; optionally observe one owned PID's NVIDIA usage."""
    reading = _empty_reading(pid)
    if os.name != "nt":
        reading["errors"].append("Windows native memory counters unavailable")
        reading["process_counter_unavailable_reason"] = "Windows native counters unavailable"
        return reading
    counter_output = None
    try:
        shell = shutil.which("powershell.exe")
        if not shell:
            raise OSError("Windows PowerShell executable is unavailable")
        process_script = ""
        if pid is not None:
            process_script = (
                "$p=@();$pe=$null;try{"
                f"$p=@(Get-CimInstance {_PROCESS_CLASS} "
                f"-Filter \"Name LIKE 'pid_{pid}_%'\")"
                "}catch{$pe='GPU Process Memory CIM query unavailable: '+"
                "$_.FullyQualifiedErrorId};"
            )
        script = (
            "$ErrorActionPreference='Stop';"
            "$m=Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory;"
            "$g=@(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory);"
            + process_script +
            "@{available=$m.AvailableMBytes;committed=$m.CommittedBytes;limit=$m.CommitLimit;"
            "adapters=@($g|Select-Object Name,DedicatedUsage,SharedUsage);"
            "processes=@($p|Select-Object Name,SharedUsage);process_error=$pe}"
            "|ConvertTo-Json -Depth 4"
        )
        counter_output = _command([shell, "-NoProfile", "-NonInteractive", "-Command", script])
        counters = json.loads(counter_output)
        reading.update(
            windows_available_bytes=int(counters["available"]) * 1024**2,
            committed_bytes=int(counters["committed"]), commit_limit_bytes=int(counters["limit"]),
        )
        luids = {luid.casefold() for luid in _nvidia_luids()}
        adapters = [row for row in counters["adapters"] if row["Name"].casefold() in luids]
        if len(adapters) != 1:
            raise ValueError
        luid = adapters[0]["Name"]
        reading.update(
            adapter=luid, gpu_dedicated_usage_bytes=int(adapters[0]["DedicatedUsage"]),
            gpu_shared_usage_bytes=int(adapters[0]["SharedUsage"]),
        )
        if pid is not None:
            _process_counter(reading, counters, pid, luid)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        reading["errors"].append("Windows memory/GPU counter or NVIDIA adapter identity unavailable")
        _counter_error(reading, "windows_memory_gpu_cim", error, counter_output)
    try:
        reading.update(_nvidia_capacity())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reading["errors"].append("NVIDIA dedicated memory capacity/free reading unavailable")
        _counter_error(reading, "nvidia_capacity_free", error)
    return reading


def _process_counter(reading: dict, counters: dict, pid: int, adapter: str) -> None:
    if counters.get("process_error"):
        reading["process_counter_unavailable_reason"] = str(counters["process_error"])
        return
    expected = f"pid_{pid}_{adapter}".casefold()
    rows = counters.get("processes") or []
    if isinstance(rows, dict):
        rows = [rows]
    matches = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("Name", "")).casefold() == expected
    ]
    if not matches:
        reading["process_counter_unavailable_reason"] = (
            "GPU Process Memory query succeeded, but no instance matches the owned PID "
            "and NVIDIA graphics DXGI LUID"
        )
        return
    if len(matches) != 1 or not _number(matches[0].get("SharedUsage")):
        reading["errors"].append("Owned NVIDIA GPU Process Memory instance is invalid or ambiguous")
        reading["process_counter_unavailable_reason"] = "Owned process counter instance invalid"
        return
    reading.update(
        gpu_process_shared_usage_bytes=matches[0]["SharedUsage"],
        process_counter_available=True, process_counter_adapter=adapter,
        process_counter_path=rf"\GPU Process Memory({matches[0]['Name']})\Shared Usage",
        process_counter_unavailable_reason=None,
    )


def sample_idle_memory(
    samples: int = 5, interval_seconds: float = 0.25, *, pid: int | None = None,
    owned_process_absent_before_launch: bool = False, reader=None,
) -> dict:
    """Keep pre-load observations as diagnostics, never as a turn-growth anchor."""
    return _sample_window(
        samples, interval_seconds, pid=pid, reader=reader,
        absent=owned_process_absent_before_launch,
    )


def sample_loaded_idle_memory(
    *, pid: int, creation: int, health_verified_at: str, reader=None,
    samples: int = 5, interval_seconds: float = 0.25,
) -> dict:
    """Capture once after owned health/model verification, before any request.

    The reader must verify ownership before/after each observation and attach
    ``process_identity_creation`` even when the optional PID counter is absent.
    """
    _validate_pid(pid)
    if pid is None or type(creation) is not int or creation <= 0 or samples != 5:
        raise ValueError("Loaded-idle requires five samples and a PID/creation binding")
    _timestamp(health_verified_at)
    return _sample_window(
        samples, interval_seconds, pid=pid, creation=creation,
        health_verified_at=health_verified_at, reader=reader,
    )


def _sample_window(
    samples, interval_seconds, *, pid, reader, absent=False, creation=None,
    health_verified_at=None,
):
    _validate_pid(pid)
    if type(samples) is not int or samples < 2:
        raise ValueError("An idle window requires at least two samples")
    if not _number(interval_seconds) or type(absent) is not bool:
        raise ValueError("Invalid idle window interval or absence evidence")
    if absent and pid is not None:
        raise ValueError("A supplied process PID cannot be absent before launch")
    started = datetime.now(UTC).isoformat()
    observations = []
    for index in range(samples):
        observation = (reader or read_memory)(pid=pid)
        if isinstance(observation, dict):
            observation = dict(observation)
            observation.setdefault("observed_at", datetime.now(UTC).isoformat())
        observations.append(observation)
        if index + 1 < samples:
            time.sleep(interval_seconds)
    ended = datetime.now(UTC).isoformat()
    baseline = dict(observations[-1]) if isinstance(observations[-1], dict) else {}
    globals_ = [
        item["gpu_shared_usage_bytes"] for item in observations
        if isinstance(item, dict) and _number(item.get("gpu_shared_usage_bytes"))
    ]
    baseline.update(
        baseline_version=3, baseline_phase="loaded_idle" if creation else "pre_load",
        raw_idle_samples=observations, sample_count=samples,
        max_global_shared_usage_bytes=max(globals_) if len(globals_) == samples else None,
        max_owned_shared_usage_bytes=None,
        window_started_at=started, window_ended_at=ended,
        sampling_source="read_memory idle window", process_baseline=None,
        process_identity={"pid": pid, "creation": creation} if creation else None,
        health_verified_at=health_verified_at,
        owned_process_absent_before_launch=absent,
    )
    if creation and all(
        isinstance(item, dict) and item.get("process_counter_available") is True
        and item.get("process_counter_pid") == pid
        and item.get("process_counter_adapter") == baseline.get("adapter")
        and item.get("process_identity_creation") == creation
        and _number(item.get("gpu_process_shared_usage_bytes"))
        for item in observations
    ):
        baseline["process_baseline"] = {
            "kind": "sampled_loaded_idle", "pid": pid, "creation": creation,
            "gpu_shared_usage_bytes": max(
                item["gpu_process_shared_usage_bytes"] for item in observations
            ),
            "evidence": "Highest owned-process counter in the five loaded-idle samples",
            "window_started_at": started, "window_ended_at": ended,
        }
        baseline["max_owned_shared_usage_bytes"] = baseline["process_baseline"][
            "gpu_shared_usage_bytes"
        ]
    return baseline


def _invalid_process_counter(reading: dict) -> bool:
    if "process_counter_available" in reading and type(reading["process_counter_available"]) is not bool:
        return True
    return reading.get("process_counter_available") is True and (
        type(reading.get("process_counter_pid")) is not int
        or not 0 < reading["process_counter_pid"] <= 0xFFFFFFFF
        or reading.get("process_counter_adapter") != reading.get("adapter")
        or not _number(reading.get("gpu_process_shared_usage_bytes"))
    )


def _invalid_reading(reading) -> bool:
    return (
        not isinstance(reading, dict)
        or any(not _number(reading.get(field)) for field in _MEMORY_FIELDS)
        or bool(reading.get("errors")) or not reading.get("adapter")
        or reading["commit_limit_bytes"] <= 0 or reading["gpu_total_bytes"] <= 0
        or reading["gpu_free_bytes"] > reading["gpu_total_bytes"]
        or _invalid_process_counter(reading)
    )


def _timestamp(value) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("An observation timestamp requires a timezone")
    return parsed


def _valid_baseline(baseline, adapter) -> bool:
    if (
        not isinstance(baseline, dict) or type(baseline.get("baseline_version")) is not int
        or baseline["baseline_version"] != 3 or baseline.get("baseline_phase") != "loaded_idle"
    ):
        return False
    samples = baseline.get("raw_idle_samples")
    count = baseline.get("sample_count")
    if (
        type(count) is not int or count != 5 or not isinstance(samples, list)
        or count != len(samples) or _invalid_reading(baseline)
        or baseline.get("adapter") != adapter or not baseline.get("sampling_source")
        or any(_invalid_reading(item) or item["adapter"] != adapter for item in samples)
    ):
        return False
    try:
        start, end = map(_timestamp, (baseline["window_started_at"], baseline["window_ended_at"]))
        times = [_timestamp(item["observed_at"]) for item in samples]
        identity = baseline["process_identity"]
        if (
            start > end or times != sorted(times) or any(not start <= t <= end for t in times)
            or _timestamp(baseline["health_verified_at"]) > start
            or type(identity["pid"]) is not int or not 0 < identity["pid"] <= 0xFFFFFFFF
            or type(identity["creation"]) is not int or identity["creation"] <= 0
            or any(
                type(item.get("process_counter_pid")) is not int
                or type(item.get("process_identity_creation")) is not int
                or item.get("process_counter_pid") != identity["pid"]
                or item.get("process_identity_creation") != identity["creation"]
                for item in samples
            )
        ):
            return False
        process = baseline.get("process_baseline")
        if process is not None:
            if (
                not isinstance(process, dict) or process.get("kind") != "sampled_loaded_idle"
                or not _number(process.get("gpu_shared_usage_bytes")) or not process.get("evidence")
                or type(process.get("pid")) is not int or type(process.get("creation")) is not int
                or process.get("pid") != identity["pid"]
                or process.get("creation") != identity["creation"]
                or process["window_started_at"] != baseline["window_started_at"]
                or process["window_ended_at"] != baseline["window_ended_at"]
                or baseline.get("max_owned_shared_usage_bytes") != process["gpu_shared_usage_bytes"]
            ):
                return False
            if not all(
                item.get("process_counter_available") is True
                and _number(item.get("gpu_process_shared_usage_bytes")) for item in samples
            ) or process["gpu_shared_usage_bytes"] != max(
                item["gpu_process_shared_usage_bytes"] for item in samples
            ):
                return False
        elif baseline.get("max_owned_shared_usage_bytes") is not None:
            return False
    except (ValueError, TypeError, KeyError):
        return False
    return (
        _number(baseline.get("max_global_shared_usage_bytes"))
        and baseline["max_global_shared_usage_bytes"]
        == max(item["gpu_shared_usage_bytes"] for item in samples)
    )


def lightning_preconditions(current: dict) -> dict:
    """V14 pre-start only; the common post-load gates remain unchanged."""
    reasons, codes = [], []
    if not isinstance(current, dict) or _invalid_reading(current) or any(
        type(current.get(field)) is not int for field in _MEMORY_FIELDS
    ) or current["committed_bytes"] > current["commit_limit_bytes"]:
        reasons.append("Lightning pre-start counters missing or invalid; start blocked")
        codes.append("lightning_counters_invalid")
    else:
        for failed, code, reason in (
            (current["gpu_total_bytes"] != LIGHTNING_GPU_TOTAL_BYTES,
             "lightning_allocation_unobserved", "Post-reboot dedicated total must be 28 GiB"),
            (current["gpu_free_bytes"] < LIGHTNING_GPU_FREE_BYTES,
             "lightning_gpu_free_low", "Lightning requires dedicated free >=22 GiB"),
            (current["windows_available_bytes"] < LIGHTNING_WINDOWS_AVAILABLE_BYTES,
             "lightning_windows_available_low", "Lightning requires Windows available >=6144 MiB"),
            ((current["committed_bytes"] + LIGHTNING_PROJECTED_COMMIT_BYTES) * 100
             > 85 * current["commit_limit_bytes"],
             "lightning_projected_commit_high",
             "Lightning requires (committed bytes +21 GiB) <=85% of commit limit"),
        ):
            if failed:
                codes.append(code)
                reasons.append(reason)
    return {"ready": not reasons, "reasons": reasons, "reason_codes": codes, "current": current}


def lightning_v15_preconditions(current: dict) -> dict:
    """Only the named, non-awardable v15 measurement has the 4096 MiB precondition."""
    result = lightning_preconditions(current)
    if "lightning_counters_invalid" not in result["reason_codes"]:
        reasons = [
            (code, reason) for code, reason in zip(
                result["reason_codes"], result["reasons"], strict=True,
            ) if code != "lightning_windows_available_low"
        ]
        if current["windows_available_bytes"] < V15_WINDOWS_PRESTART_BYTES:
            reasons.append((
                "lightning_windows_available_low",
                "V15 measurement requires Windows available >=4096 MiB before launch",
            ))
        result["reason_codes"] = [code for code, _ in reasons]
        result["reasons"] = [reason for _, reason in reasons]
    return {
        **result, "ready": False, "diagnostic_safe": not result["reasons"],
        "diagnostic_only": True, "acceptance_eligible": False,
        "diagnostic_profile": V15_MEASUREMENT_PROFILE,
    }


def lightning_v15_memory_gates(
    current: dict, baseline: dict | None, *, phase: str = "turn",
) -> dict:
    """Retain every normal gate except the explicitly authorized Windows safety floor."""
    if not isinstance(current, dict):
        current = {}
    result = memory_gates(current, baseline, phase=phase)
    reasons = [
        (code, reason) for code, reason in zip(
            result["reason_codes"], result["reasons"], strict=True,
        ) if code != "windows_available_low"
    ]
    if any(type(current.get(field)) is not int for field in _MEMORY_FIELDS):
        reasons.append(("measurement_counters_invalid", "V15 requires measurable integer counters"))
    elif current["windows_available_bytes"] < V15_WINDOWS_SAFETY_BYTES:
        reasons.append(("measurement_windows_safety_stop", "Windows available below 2048 MiB"))
    if current.get("gpu_total_bytes") != LIGHTNING_GPU_TOTAL_BYTES:
        reasons.append(("measurement_allocation_changed", "V15 measurement requires observed 28 GiB"))
    result.update(
        ready=False, diagnostic_safe=not reasons, diagnostic_only=True, acceptance_eligible=False,
        diagnostic_profile=V15_MEASUREMENT_PROFILE,
        reason_codes=[code for code, _ in reasons], reasons=[reason for _, reason in reasons],
        windows_pressure=(
            current["windows_available_bytes"] < V15_WINDOWS_PRESTART_BYTES
            if type(current.get("windows_available_bytes")) is int else None
        ),
    )
    return result


def memory_gates(current: dict, baseline: dict | None, *, phase: str = "turn") -> dict:
    """Load records shared counters; turns require the same owned loaded-idle window."""
    if phase not in {"load", "turn"}:
        raise ValueError("Memory phase must be load or turn")
    missing = [
        key for key in _MEMORY_FIELDS if not _number(current.get(key))
    ]
    reasons, codes = [], []

    def reject(code: str, reason: str) -> None:
        codes.append(code)
        reasons.append(reason)

    if missing or current.get("errors"):
        reject("memory_counters_unmeasurable", "SC-4 memory counters unmeasurable: " + ", ".join(missing))
    elif (
        current["commit_limit_bytes"] <= 0 or current["gpu_total_bytes"] <= 0
        or current["gpu_free_bytes"] > current["gpu_total_bytes"]
    ):
        reject("memory_capacity_invalid", "SC-4 memory capacity counters invalid")
    else:
        if current["windows_available_bytes"] < 4 * GIB:
            reject("windows_available_low", "Windows available memory below 4 GiB")
        if current["committed_bytes"] > current["commit_limit_bytes"] * 0.85:
            reject("windows_commit_high", "Windows committed memory exceeds 85%")
        if current["gpu_free_bytes"] < 2 * GIB:
            reject("gpu_headroom_low", "Dedicated GPU free memory below 2 GiB")
    if not current.get("adapter"):
        reject("adapter_identity_invalid", "NVIDIA adapter identity is unverified")
    if _invalid_process_counter(current):
        reject("process_counter_invalid", "Owned NVIDIA GPU Process Memory counter is invalid")
    source, idle, usage, growth, fallback = None, None, None, None, None
    valid_baseline = _valid_baseline(baseline, current.get("adapter"))
    if phase == "load":
        baseline_status = "record_only_at_load"
    elif not valid_baseline:
        baseline_status = "legacy_unverified"
        reject(
            "idle_baseline_invalid",
            "Verified five-sample loaded-idle baseline is missing or invalid; legacy-unverified",
        )
    else:
        baseline_status = "loaded_idle_verified"
        identity = baseline["process_identity"]
        if (
            type(current.get("process_counter_pid")) is not int
            or type(current.get("process_identity_creation")) is not int
            or current.get("process_counter_pid") != identity["pid"]
            or current.get("process_identity_creation") != identity["creation"]
        ):
            baseline_status = "identity_mismatch"
            reject("idle_process_baseline_invalid", "Loaded-idle PID/creation binding differs")
        elif current.get("process_counter_available") is True:
            process = baseline.get("process_baseline")
            if process is None:
                reject(
                    "idle_process_baseline_invalid",
                    "Owned counter is available but its loaded-idle samples are unavailable; "
                    "global/process mixing is forbidden",
                )
            else:
                source, idle = "gpu_process_memory", process["gpu_shared_usage_bytes"]
                usage = current.get("gpu_process_shared_usage_bytes")
        else:
            source, idle = "gpu_adapter_memory", baseline["max_global_shared_usage_bytes"]
            usage = current.get("gpu_shared_usage_bytes")
            fallback = current.get("process_counter_unavailable_reason") or (
                "Owned GPU Process Memory counter unavailable; sampled-global loaded-idle fallback"
            )
        if _number(usage) and _number(idle):
            growth = usage - idle
            if growth > SHARED_TOLERANCE_BYTES:
                reject(
                    "shared_growth_exceeded",
                    "Shared GPU memory has grown more than 64 MB above its highest loaded-idle sample",
                )
    return {
        "ready": not reasons, "reasons": reasons, "reason_codes": codes,
        "current": current, "baseline": baseline, "phase": phase,
        "baseline_status": baseline_status, "shared_counter_source": source,
        "baseline_shared_usage_bytes": idle, "current_shared_usage_bytes": usage,
        "shared_growth_bytes": growth, "shared_tolerance_bytes": SHARED_TOLERANCE_BYTES,
        "shared_threshold_rule": "growth > 64000000 bytes; equality passes",
        "shared_counter_fallback_reason": fallback,
        "global_shared_usage_bytes": current.get("gpu_shared_usage_bytes"),
        "owned_shared_usage_bytes": current.get("gpu_process_shared_usage_bytes"),
        "max_global_shared_usage_bytes": (
            baseline.get("max_global_shared_usage_bytes") if isinstance(baseline, dict) else None
        ),
    }
