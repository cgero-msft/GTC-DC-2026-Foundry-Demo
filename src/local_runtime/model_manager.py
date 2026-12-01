"""Explicitly approved, cached-only llama-server process ownership on Windows."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import http.client
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from local_runtime.metrics import (
    V15_MEASUREMENT_PROFILE,
    lightning_preconditions,
    lightning_v15_memory_gates,
    lightning_v15_preconditions,
    memory_gates,
    read_memory,
    sample_idle_memory,
    sample_loaded_idle_memory,
)

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS = ROOT
MODELS = {
    "nano": {
        "alias": "nemotron-3-nano-4b", "filename": "NVIDIA-Nemotron3-Nano-4B-Q4_K_M.gguf",
        "sha256": "be5d9a656a51922f24f1f09a759cebb694e1f5d9728bf0ef9f8c972c5a0b5ef2",
    },
    "lightning": {
        "alias": "nemotron-3.5-lightning-q4_0",
        "repository": "ggml-org/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-GGUF",
        "revision": "ba87e1d2152af029eb0e392b155c72c0dd92aa5b",
        "filename": "NVIDIA-Nemotron-3.5-Lightning-30B-A3B-Q4_0.gguf",
        "bytes": 18898091584,
        "sha256": "61f87e75974e4b535dcdf9aad056541a9514f1dfa4538b463b081d19b7a00e3c",
    },
}
_LOCK = threading.Lock()


class LocalRuntimeError(RuntimeError):
    """Fixed, non-secret local diagnostics."""


def safe_output_path(value: Path | str, *, must_exist: bool = False) -> Path:
    raw = Path(value)
    if (
        not raw.is_absolute() or ".." in raw.parts or raw.drive.startswith("\\")
        or any(":" in part for part in raw.parts[1:])
    ):
        raise LocalRuntimeError("Use an explicit repository-local path without traversal or ADS")
    for component in (raw, *raw.parents):
        if component.is_symlink() or component.is_junction():
            raise LocalRuntimeError("Symlink/junction paths are not approved")
    result = raw.resolve()
    if not result.is_relative_to(OUTPUTS.resolve()) or result == OUTPUTS.resolve():
        raise LocalRuntimeError("Runtime artifacts must remain inside this repository")
    if must_exist and not result.is_file():
        raise LocalRuntimeError("Required cached binary/model/file is missing; no download attempted")
    return result


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_arm64_pe(path: Path) -> None:
    with path.open("rb") as source:
        header = source.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise LocalRuntimeError("Trusted executable must be a native Windows ARM64 PE")
        offset = int.from_bytes(header[60:64], "little")
        if not 64 <= offset <= 1_048_576:
            raise LocalRuntimeError("Native executable PE header is invalid")
        source.seek(offset)
        if source.read(6) != b"PE\0\0\x64\xaa":
            raise LocalRuntimeError("Trusted executable must be native ARM64, not x64 emulation")


def trusted_file(value: Path | str | None, digest: str | None, *, binary: bool = False) -> Path:
    if value is None or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise LocalRuntimeError("Explicit preexisting path and approved SHA-256 are required")
    path = safe_output_path(value, must_exist=True)
    if binary and path.name.lower() != "llama-server.exe":
        raise LocalRuntimeError("Only an explicitly trusted llama-server.exe is supported")
    if _digest(path) != digest:
        raise LocalRuntimeError("Cached file does not match the approved SHA-256")
    if binary:
        verify_arm64_pe(path)
    return path


def trusted_lightning_file(value: Path | str | None, digest: str | None) -> Path:
    pin = MODELS["lightning"]
    if value is None or Path(value).name != pin["filename"] or digest != pin["sha256"]:
        raise LocalRuntimeError("Lightning requires the pinned main Q4_0 filename and SHA-256; no MTP")
    path = safe_output_path(value, must_exist=True)
    if path.stat().st_size != pin["bytes"]:
        raise LocalRuntimeError("Lightning main file is incomplete or wrong-sized; not hashed")
    return trusted_file(path, digest)


def _kernel():
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.GetProcessTimes.argtypes = [w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4)]
    kernel.QueryFullProcessImageNameW.argtypes = [
        w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD),
    ]
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    return kernel


def _identity_from_handle(kernel, handle) -> dict:
    from ctypes import wintypes as w

    times = [w.FILETIME() for _ in range(4)]
    path = ctypes.create_unicode_buffer(32768)
    size = w.DWORD(len(path))
    if (
        not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times))
        or not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
    ):
        raise LocalRuntimeError("Process creation fingerprint cannot be verified")
    return {
        "creation": (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime,
        "executable": str(Path(path.value).resolve()),
    }


def _process_info(pid: int) -> dict | None:
    if os.name != "nt":
        raise LocalRuntimeError("Native Windows process ownership is required")
    kernel = _kernel()
    handle = kernel.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return None
        raise LocalRuntimeError("Process identity is inaccessible; process will be left alone")
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return None
        return _identity_from_handle(kernel, handle)
    finally:
        kernel.CloseHandle(handle)


def _terminate_owned(state: dict, timeout: float) -> None:
    if os.name != "nt":
        raise LocalRuntimeError("Native Windows process ownership is required")
    kernel = _kernel()
    handle = kernel.OpenProcess(0x1000 | 0x00100000 | 0x0001, False, state["pid"])
    if not handle:
        if ctypes.get_last_error() == 87:
            return
        raise LocalRuntimeError("Owned process handle inaccessible; process left alone")
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return
        if _identity_from_handle(kernel, handle) != state["fingerprint"]:
            raise LocalRuntimeError("PID creation/executable differs; user process left alone")
        if not kernel.TerminateProcess(handle, 0):
            raise LocalRuntimeError("Could not stop the verified owned process")
        if kernel.WaitForSingleObject(handle, int(timeout * 1000)) != 0:
            raise LocalRuntimeError("Owned process did not stop within the timeout")
    finally:
        kernel.CloseHandle(handle)


def _port_available() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if os.name == "nt":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", 8000))
        except OSError:
            return False
    return True


def _listener_pid() -> int | None:
    from ctypes import wintypes as w

    class Row(ctypes.Structure):
        _fields_ = [
            ("state", w.DWORD), ("local_address", w.DWORD), ("local_port", w.DWORD),
            ("remote_address", w.DWORD), ("remote_port", w.DWORD), ("pid", w.DWORD),
        ]

    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.DWORD), w.BOOL, w.ULONG, w.ULONG, w.ULONG]
    query.restype = w.DWORD
    size = w.DWORD()
    if query(None, ctypes.byref(size), False, socket.AF_INET, 3, 0) not in {0, 122}:
        raise LocalRuntimeError("Loopback listener ownership cannot be measured")
    buffer = ctypes.create_string_buffer(size.value)
    if query(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0) != 0:
        raise LocalRuntimeError("Loopback listener ownership cannot be measured")
    count = ctypes.cast(buffer, ctypes.POINTER(w.DWORD)).contents.value
    if count > (size.value - 4) // ctypes.sizeof(Row):
        raise LocalRuntimeError("Loopback listener ownership table is invalid")
    rows = ctypes.cast(ctypes.addressof(buffer) + 4, ctypes.POINTER(Row))
    pids = [
        rows[index].pid for index in range(count)
        if rows[index].local_address == int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
        and socket.ntohs(rows[index].local_port & 0xFFFF) == 8000
    ]
    return pids[0] if len(pids) == 1 else None


def _loopback_json(path: str, timeout: float = 1) -> dict:
    if path not in {"/health", "/v1/models", "/props"}:
        raise LocalRuntimeError("Only loopback readiness GETs are allowed")
    connection = http.client.HTTPConnection("127.0.0.1", 8000, timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        content = response.read(65537)
        if response.status != 200 or len(content) > 65536:
            raise LocalRuntimeError("Local model readiness response is invalid")
        value = json.loads(content)
        if not isinstance(value, dict):
            raise TypeError
        return value
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        raise LocalRuntimeError("Loopback model is not responsive/ready") from None
    finally:
        connection.close()


def _verify_health(alias: str, timeout: float = 1, pid: int | None = None) -> None:
    if pid is not None and _listener_pid() != pid:
        raise LocalRuntimeError("Loopback listener is not owned by the launched PID")
    if _loopback_json("/health", timeout).get("status") != "ok":
        raise LocalRuntimeError("Local model health is not ready")
    models = _loopback_json("/v1/models", timeout).get("data")
    if (
        not isinstance(models, list) or any(not isinstance(row, dict) for row in models)
        or [row.get("id") for row in models] != [alias]
    ):
        raise LocalRuntimeError("Loopback loaded model identity differs from the selected alias")


def _state_directory(data_dir: Path | str | None) -> Path:
    directory = safe_output_path(
        data_dir or os.environ.get("LOCAL_RUNTIME_STATE_DIR") or ROOT / "data" / "local-runtime"
    )
    protected = [ROOT / name for name in ("src", "scripts", "tests", "docs")]
    protected.extend([
        safe_output_path(os.environ.get("LOCAL_DATA_DIR") or ROOT / "data" / "cache"),
        safe_output_path(os.environ.get("OUTBOX_DIR") or ROOT / "data" / "cache" / "outbox"),
    ])
    if any(directory.is_relative_to(path) or path.is_relative_to(directory) for path in protected):
        raise LocalRuntimeError("Mutable process state must not overlap source, snapshot or outbox")
    return directory


def _read_state(directory: Path) -> dict | None:
    path = safe_output_path(directory / "llama-process.json")
    if not path.exists():
        return None
    try:
        if path.stat().st_size > 8_388_608:
            raise ValueError
        value = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(value, dict) or value.get("owner") != "contoso-field-agent-llama-v1"
            or value.get("model") not in MODELS or type(value.get("pid")) is not int
            or value["pid"] <= 0 or value.get("status") not in {"starting", "running", "stopped"}
            or not isinstance(value.get("fingerprint"), dict)
            or type(value["fingerprint"].get("creation")) is not int
            or value["fingerprint"]["creation"] <= 0
            or set(value["fingerprint"]) != {"creation", "executable"}
            or value.get("diagnostic_profile") not in {None, V15_MEASUREMENT_PROFILE}
            or value.get("diagnostic_profile") == V15_MEASUREMENT_PROFILE and (
                value["model"] != "lightning" or value.get("no_mmap") is not True
                or value.get("diagnostic_shared_growth") is not False
            )
        ):
            raise ValueError
        safe_output_path(value["fingerprint"]["executable"])
        return value
    except (OSError, ValueError, TypeError, KeyError):
        raise LocalRuntimeError("Owned-process state is invalid; no process will be changed") from None


def _write_state(directory: Path, state: dict) -> None:
    stage = safe_output_path(directory / f"llama-process-{uuid4().hex}.json")
    with stage.open("x", encoding="utf-8") as destination:
        json.dump(state, destination, sort_keys=True)
        destination.flush()
        os.fsync(destination.fileno())
    os.replace(stage, safe_output_path(directory / "llama-process.json"))


@contextmanager
def _operation_lock(directory: Path):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    path = safe_output_path(directory / "llama-process.lock")
    with _LOCK, path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise LocalRuntimeError("Another model operation is in progress") from None
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _result(readiness: str, reason: str, state: dict | None = None, memory=None) -> dict:
    if state and state.get("diagnostic_profile") == V15_MEASUREMENT_PROFILE:
        if memory is not None:
            memory = {
                **memory, "ready": False, "diagnostic_only": True, "acceptance_eligible": False,
                "diagnostic_profile": V15_MEASUREMENT_PROFILE,
            }
        if readiness == "READY":
            readiness = "DIAGNOSTIC"
    if memory is not None and state is not None:
        memory = {**memory, "preload_baseline": state.get("preload_baseline")}
    result = {
        "readiness": readiness,
        "current_model": MODELS[state["model"]]["alias"] if state else None,
        "targets": [
            {"id": "nano", "label": "Nemotron 3 Nano 4B", "approval_required": True},
            {"id": "lightning", "label": "Lightning Q4_0", "approval_required": True},
            {"id": "foundrylocal", "label": "Foundry Local fallback",
             "blocked": "Exact cached fallback/EP and ownership not yet approved"},
        ],
        "provider": None, "requested_provider": "CUDA", "runtime": "llamacpp", "reason": reason,
        "pid": state["pid"] if state else None, "memory": memory,
        "diagnostic_only": (
            state.get("diagnostic_shared_growth") is True
            or state.get("diagnostic_profile") == V15_MEASUREMENT_PROFILE
        ) if state else False,
        "process_identity": {
            "pid": state["pid"], "creation": state["fingerprint"]["creation"],
            "executable_sha256": state.get("executable_sha256"),
        } if state else None,
    }
    if state and state.get("diagnostic_profile") == V15_MEASUREMENT_PROFILE:
        result.update(
            diagnostic_profile=V15_MEASUREMENT_PROFILE, acceptance_eligible=False,
        )
    return result


def _gpu_log_evidence(
    text: str, *, expected_filename: str, expected_path: str | None,
) -> dict:
    """Parse b11799 load phases; fitting estimates are not allocated weights."""
    result = {"verified": False, "provider": None, "source": "owned-llama-startup-log"}
    if len(text) > 1_048_576 or not text.endswith("\n"):
        return result
    selected = None
    phase = None
    initialized = fitting = fitted = loaded = listening = False
    fit_phases = 0
    loaded_line = listening_line = None

    def model_path(value: str) -> PureWindowsPath | None:
        candidate = PureWindowsPath(value)
        if (
            not candidate.is_absolute() or candidate.drive.startswith("\\")
            or ".." in candidate.parts or any(":" in part for part in candidate.parts[1:])
            or "\ufffd" in value or "\0" in value
            or not candidate.is_relative_to(PureWindowsPath(str(OUTPUTS)))
            or candidate.name != expected_filename
            or (expected_path is not None and candidate != PureWindowsPath(expected_path))
        ):
            return None
        return candidate

    for number, raw in enumerate(text.splitlines(), 1):
        prefix = re.fullmatch(r"\d+(?:\.\d+){3}\s+([A-Z])\s+(.*)", raw)
        level, line = prefix.groups() if prefix else (None, raw)
        if level in {"E", "F"} or re.search(
            r"^(?:error:|(?:llama_model_load(?:_from_file)?|common_init_from_params|"
            r"load_tensors|ggml_\w+|(?:srv\s+)?load_model):.*\b(?:error|failed|unable)\b)",
            line, re.IGNORECASE,
        ):
            return result
        if re.fullmatch(r"srv\s+llama_server: initializing \.\.\.", line):
            if initialized or selected is not None:
                return result
            initialized = True
            continue
        selection = re.fullmatch(r"srv\s+load_model: loading model '(.+)'", line)
        if re.match(r"srv\s+load_model: loading model\b", line) and not selection:
            return result
        if selection:
            if not initialized or selected is not None:
                return result
            selected = model_path(selection[1])
            if selected is None:
                return result
            continue
        local_path = re.fullmatch(r"srv\s+load_model: local path '(.+)'", line)
        if local_path:
            if selected is None or model_path(local_path[1]) != selected:
                return result
            continue
        if re.match(
            r"srv\s+(?:load_model|llama_server): (?:unloading|reloading|shutting down|exiting)\b",
            line,
        ):
            return result
        if re.fullmatch(r"cmn\s+common_init_: fitting params to device memory \.\.\.", line):
            if selected is None or fitting or fitted or phase is not None or loaded:
                return result
            fitting = True
            continue
        if line.startswith("common_params_fit_impl: getting device memory data"):
            if not fitting or loaded:
                return result
            continue
        if line == "common_fit_params: successfully fit params to free device memory":
            if not fitting or loaded:
                return result
            fitting, fitted, phase = False, True, None
            continue
        metadata = re.fullmatch(
            r"llama_model_loader: loaded meta data with \d+ key-value pairs and \d+ tensors "
            r"from (.+) \(version .+\)", line,
        )
        if line.startswith("llama_model_loader: loaded meta data") and not metadata:
            return result
        if metadata:
            if (
                selected is None or model_path(metadata[1]) != selected or loaded
                or (phase is not None and not fitting)
            ):
                return result
            phase = {"start_line": number, "tensors": False, "offload": None, "buffers": {}}
            fit_phases += int(fitting)
            continue
        if line.startswith("load_tensors: loading model tensors,"):
            if phase is None or phase["tensors"] or loaded:
                return result
            phase["tensors"] = True
            continue
        offload = re.fullmatch(r"load_tensors: offloaded (\d+)/(\d+) layers to GPU", line)
        if line.startswith("load_tensors: offloaded ") and not offload:
            return result
        if offload:
            if phase is None or not phase["tensors"] or phase["offload"] is not None or loaded:
                return result
            try:
                phase["offload"] = tuple(map(int, offload.groups()))
            except ValueError:
                return result
            continue
        buffer = re.fullmatch(
            r"load_tensors:\s+(CUDA\d+) model buffer size\s*=\s*(\d+(?:\.\d+)?) MiB", line,
        )
        if re.match(r"load_tensors:\s+CUDA\d+ model buffer size", line) and not buffer:
            return result
        if buffer:
            if (
                phase is None or phase["offload"] is None or loaded
                or buffer[1] in phase["buffers"]
            ):
                return result
            allocated = float(buffer[2])
            if not math.isfinite(allocated):
                return result
            phase["buffers"][buffer[1]] = allocated
            continue
        if re.fullmatch(r"srv\s+llama_server: model loaded", line):
            if (
                fitting or loaded or phase is None or phase["offload"] is None
                or not phase["buffers"]
            ):
                return result
            layers, total = phase["offload"]
            allocated = sum(phase["buffers"].values())
            if layers != total or layers <= 0 or not 0 < allocated < math.inf:
                return result
            loaded, loaded_line = True, number
            continue
        if re.fullmatch(r"srv\s+llama_server: listening on http://127\.0\.0\.1:8000", line):
            if not loaded or listening:
                return result
            listening, listening_line = True, number
    if loaded and listening:
        result.update(
            verified=True, provider="CUDA", phase="final-actual-load",
            offloaded_layers=layers, total_layers=total, cuda_model_buffer_mib=allocated,
            cuda_model_buffers_mib=phase["buffers"], fit_phases_ignored=fit_phases,
            load_started_line=phase["start_line"], model_loaded_line=loaded_line,
            listening_line=listening_line, evidence_scope="backend-reported-allocation",
        )
    return result


def _gpu_offload(directory: Path, state: dict) -> dict:
    """Observe only a complete, model-matched owned startup log, not GPU residency."""
    result = {"verified": False, "provider": None, "source": "owned-llama-startup-log"}
    name = state.get("log_name")
    if not isinstance(name, str) or not re.fullmatch(r"llama-server-[0-9a-f]{32}\.log", name):
        return result
    model, digest = state.get("model"), state.get("gguf_sha256")
    if (
        not isinstance(model, str) or model not in MODELS
        or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        return result
    try:
        expected = state.get("gguf_path")
        if expected is not None:
            if not isinstance(expected, str):
                return result
            expected = safe_output_path(expected)
            filename = expected.name
            if expected.suffix.lower() != ".gguf":
                return result
        elif model == "nano":
            filename = MODELS["nano"]["filename"]
        else:
            return result
        if model == "nano" and (
            filename != MODELS["nano"]["filename"] or digest != MODELS["nano"]["sha256"]
        ):
            return result
        if model == "lightning" and (
            filename != MODELS["lightning"]["filename"] or digest != MODELS["lightning"]["sha256"]
        ):
            return result
        path = safe_output_path(directory / name, must_exist=True)
        with path.open("rb") as source:
            content = source.read(1_048_577)
        if len(content) > 1_048_576:
            return result
        # Native diagnostics may contain non-UTF-8 glyphs; evidence tokens and paths stay exact.
        text = content.decode("utf-8", errors="replace")
    except (OSError, ValueError, LocalRuntimeError):
        return result
    result = _gpu_log_evidence(
        text, expected_filename=filename, expected_path=str(expected) if expected else None,
    )
    result["model_identity_source"] = (
        "approved-gguf-path" if expected else "pinned-nano-filename-and-state-sha256"
    )
    return result


def _status(directory: Path) -> dict:
    state = _read_state(directory)
    measurement = bool(state and state.get("diagnostic_profile") == V15_MEASUREMENT_PROFILE)
    if not state or state["status"] == "stopped":
        current = read_memory()
        return _result(
            "STOPPED", "No manager-owned model is running",
            state if measurement else None,
            memory=lightning_v15_memory_gates(current, None, phase="load")
            if measurement else memory_gates(current, None, phase="load"),
        )
    if _process_info(state["pid"]) != state["fingerprint"]:
        return _result(
            "BLOCKED", "Owned PID exited or fingerprint changed; process left alone",
            state if measurement else None,
        )
    current = read_memory(pid=state["pid"])
    current["process_identity_creation"] = state["fingerprint"]["creation"]
    if _process_info(state["pid"]) != state["fingerprint"]:
        return _result("BLOCKED", "Owned PID changed during memory measurement; process left alone")
    try:
        _verify_health(MODELS[state["model"]]["alias"], 1, state["pid"])
    except LocalRuntimeError as error:
        return _result("BLOCKED", str(error), state, memory_gates(current, state.get("baseline")))
    if _process_info(state["pid"]) != state["fingerprint"]:
        return _result(
            "BLOCKED", "Owned PID changed during health verification; process left alone", state,
            memory_gates(current, state.get("baseline")),
        )
    memory = (
        lightning_v15_memory_gates(current, state.get("baseline")) if measurement
        else memory_gates(current, state.get("baseline"))
    )
    result = _result(
        "READY" if memory["ready"] else "BLOCKED",
        "Owned process responsive with verified model identity" if memory["ready"]
        else "; ".join(memory["reasons"]),
        state, memory,
    )
    result["gpu_offload"] = _gpu_offload(directory, state)
    result["provider"] = result["gpu_offload"]["provider"]
    if measurement:
        result["readiness"] = "DIAGNOSTIC" if memory["diagnostic_safe"] else "BLOCKED"
        result["reason"] = (
            "V15 measurement only; never memory, SC-4 or AC-8 acceptance"
            if memory["diagnostic_safe"] else "; ".join(memory["reasons"])
        )
    if state.get("diagnostic_shared_growth") is True:
        result["diagnostic_only"] = True
        if memory["ready"] or _shared_only(memory):
            result["readiness"] = "DIAGNOSTIC"
            result["reason"] = "Diagnostic-only process; shared-memory result cannot award acceptance"
    return result


def _shared_only(gates: dict) -> bool:
    return gates.get("reason_codes") == ["shared_growth_exceeded"]


def _local_llm(
    action: str, model: str = "nano", *, approved: bool = False,
    executable: Path | str | None = None, gguf: Path | str | None = None,
    executable_sha256: str | None = None, gguf_sha256: str | None = None,
    data_dir: Path | str | None = None, timeout_seconds: int = 30,
    expected_identity: dict | None = None,
    diagnostic_shared_growth: bool = False,
    post_reboot_stage_ready: bool = False,
    diagnostic_profile: str | None = None,
) -> dict:
    """No downloads; start requires approval of the exact cached files and execution."""
    if action not in {"start", "stop", "status"} or model not in {*MODELS, "foundrylocal"}:
        raise LocalRuntimeError("Expected action start/stop/status and model nano/lightning/foundrylocal")
    if (
        type(approved) is not bool or type(diagnostic_shared_growth) is not bool
        or type(post_reboot_stage_ready) is not bool
        or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 300
    ):
        raise LocalRuntimeError("Invalid approval or bounded timeout")
    measurement = diagnostic_profile == V15_MEASUREMENT_PROFILE
    if diagnostic_profile is not None and (
        not measurement or action != "start" or model != "lightning"
        or diagnostic_shared_growth or not post_reboot_stage_ready
    ):
        raise LocalRuntimeError("V15 diagnostic profile is start-only, Lightning-only and no-mmap-only")
    directory = _state_directory(data_dir)
    if action == "status":
        return _status(directory)
    if os.name != "nt":
        raise LocalRuntimeError("Native Windows is required for local model process control")
    if action == "start" and not approved:
        return _result("BLOCKED", "Explicit human approval of exact files and model start is required")
    if action == "start" and model == "lightning" and (
        not post_reboot_stage_ready or diagnostic_shared_growth
    ):
        return _result(
            "BLOCKED", "Lightning requires explicit post-reboot stage readiness and normal hard gates",
        )
    with _operation_lock(directory):
        state = _read_state(directory)
        if action == "stop":
            if not state or state["status"] == "stopped":
                return _result(
                    "STOPPED", "No manager-owned model to stop",
                    state if state and state.get("diagnostic_profile") else None,
                )
            identity = {
                "pid": state["pid"], "creation": state["fingerprint"]["creation"],
                "executable_sha256": state.get("executable_sha256"),
            }
            if expected_identity is not None and identity != expected_identity:
                return _result("BLOCKED", "Controller-owned process identity changed; process left alone")
            _terminate_owned(state, min(timeout_seconds, 10))
            state["status"] = "stopped"
            _write_state(directory, state)
            return _result(
                "STOPPED", "Only the verified manager-owned PID was stopped",
                state if state.get("diagnostic_profile") else None,
            )
        if state and state["status"] != "stopped" and _process_info(state["pid"]) is not None:
            raise LocalRuntimeError("Stop the existing owned model before switching or starting")
        if model == "foundrylocal":
            return _result("BLOCKED", "Foundry fallback exact cached variant/EP and ownership unapproved")
        binary = trusted_file(executable, executable_sha256, binary=True)
        weights = (
            trusted_lightning_file(gguf, gguf_sha256) if model == "lightning"
            else trusted_file(gguf, gguf_sha256)
        )
        if weights.suffix.lower() != ".gguf":
            raise LocalRuntimeError("A preexisting GGUF is required")
        if model == "nano" and (
            weights.name != MODELS["nano"]["filename"] or gguf_sha256 != MODELS["nano"]["sha256"]
        ):
            raise LocalRuntimeError("Nano must be the verified NVIDIA Q4_K_M asset")
        if not _port_available():
            raise LocalRuntimeError("Loopback port 8000 is busy; user process left alone")
        preload = sample_idle_memory(
            owned_process_absent_before_launch=True, reader=read_memory,
        )
        for observation in preload["raw_idle_samples"]:
            if model == "lightning":
                preconditions = (
                    lightning_v15_preconditions(observation) if measurement
                    else lightning_preconditions(observation)
                )
                if not preconditions.get("diagnostic_safe", preconditions["ready"]):
                    preconditions["preload_baseline"] = preload
                    return _result(
                        "BLOCKED", "; ".join(preconditions["reasons"]), memory=preconditions,
                    )
            gates = (
                lightning_v15_memory_gates(observation, None, phase="load") if measurement
                else memory_gates(observation, None, phase="load")
            )
            if not gates.get("diagnostic_safe", gates["ready"]):
                gates["preload_baseline"] = preload
                return _result("BLOCKED", "; ".join(gates["reasons"]), memory=gates)
        deadline = time.monotonic() + timeout_seconds
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("LLAMA_", "HF_", "CUDA_", "GGML_"))
        }
        help_result = subprocess.run(
            [str(binary), "--help"], capture_output=True, text=True, check=True,
            timeout=min(5, timeout_seconds), env=environment,
        )
        required = [
            "--alias", "--jinja", "-ngl", "-fa", "-c", "--parallel", "--temp", "--top-p",
            "--host", "--port", "--offline", "--log-verbosity",
        ]
        if any(flag not in help_result.stdout for flag in required):
            raise LocalRuntimeError("Trusted llama-server help differs from the verified contract")
        if measurement and not re.search(
            r"(?<![\w-])--no-mmap(?![\w-])", help_result.stdout,
        ):
            raise LocalRuntimeError("Pinned binary help does not support exact --no-mmap")
        version = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, check=True,
            timeout=min(5, max(0.1, deadline - time.monotonic())), env=environment,
        )
        if not re.search(r"\b(?:b)?11799\b", version.stdout + version.stderr):
            raise LocalRuntimeError("Trusted llama-server must be the verified b11799 build")
        arguments = [
            str(binary), "-m", str(weights), "--alias", MODELS[model]["alias"], "--jinja",
            "-ngl", "99", "-fa", "on", "-c", "32768", "--parallel", "1",
            "--temp", "1.0", "--top-p", "0.95", "--host", "127.0.0.1", "--port", "8000",
            "--offline", "--log-verbosity", "5",
        ]
        if measurement:
            arguments.append("--no-mmap")
        log_path = safe_output_path(directory / f"llama-server-{uuid4().hex}.log")
        with log_path.open("xb") as log:
            process = subprocess.Popen(
                arguments, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                cwd=binary.parent, env=environment,
            )
        fingerprint = _process_info(process.pid)
        if not fingerprint or fingerprint["executable"] != str(binary):
            process.terminate()
            process.wait(timeout=5)
            raise LocalRuntimeError("Launched process could not establish its creation fingerprint")
        state = {
            "owner": "contoso-field-agent-llama-v1", "pid": process.pid, "fingerprint": fingerprint,
            "model": model, "status": "starting", "baseline": None,
            "preload_baseline": preload, "load_memory_observations": [],
            "executable_sha256": executable_sha256, "gguf_sha256": gguf_sha256,
            "gguf_path": str(weights), "log_name": log_path.name,
            "diagnostic_shared_growth": diagnostic_shared_growth,
        }
        if measurement:
            state.update(diagnostic_profile=diagnostic_profile, no_mmap=True)

        def observe_load(*, pid):
            if time.monotonic() >= deadline:
                raise LocalRuntimeError("Model startup timed out during memory verification")
            if process.poll() is not None or _process_info(pid) != fingerprint:
                raise LocalRuntimeError("Owned process exited during memory verification")
            current = read_memory(pid=pid)
            current["process_identity_creation"] = fingerprint["creation"]
            state["load_memory_observations"].append(current)
            if process.poll() is not None or _process_info(pid) != fingerprint:
                raise LocalRuntimeError("Owned process changed during memory verification")
            gates = (
                lightning_v15_memory_gates(current, None, phase="load") if measurement
                else memory_gates(current, None, phase="load")
            )
            state["last_memory_gates"] = gates
            if not gates.get("diagnostic_safe", gates["ready"]):
                raise LocalRuntimeError("; ".join(gates["reasons"]))
            if time.monotonic() >= deadline:
                raise LocalRuntimeError("Model startup timed out during memory verification")
            return current

        try:
            _write_state(directory, state)
            while time.monotonic() < deadline:
                if process.poll() is not None or _process_info(process.pid) != fingerprint:
                    raise LocalRuntimeError("Owned llama-server exited before readiness")
                observe_load(pid=process.pid)
                try:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    _verify_health(MODELS[model]["alias"], min(1, remaining), process.pid)
                except LocalRuntimeError:
                    time.sleep(min(0.1, max(0, deadline - time.monotonic())))
                    continue
                health_verified_at = datetime.now(UTC).isoformat()
                state["health_verified_at"] = health_verified_at
                baseline = sample_loaded_idle_memory(
                    pid=process.pid, creation=fingerprint["creation"],
                    health_verified_at=health_verified_at, reader=observe_load,
                )
                state["baseline"] = baseline
                gates = (
                    lightning_v15_memory_gates(baseline, baseline) if measurement
                    else memory_gates(baseline, baseline)
                )
                state["last_memory_gates"] = gates
                if not gates.get("diagnostic_safe", gates["ready"]) and not (
                    diagnostic_shared_growth and _shared_only(gates)
                ):
                    raise LocalRuntimeError("; ".join(gates["reasons"]))
                if process.poll() is not None or _process_info(process.pid) != fingerprint:
                    raise LocalRuntimeError("Owned process exited during readiness verification")
                if time.monotonic() >= deadline:
                    raise LocalRuntimeError("Model startup timed out during memory verification")
                state["status"] = "running"
                _write_state(directory, state)
                return _result(
                    "DIAGNOSTIC" if diagnostic_shared_growth or measurement else "READY",
                    "Diagnostic-only process; memory acceptance is not awarded"
                    if diagnostic_shared_growth or measurement
                    else "Owned process and selected model verified",
                    state, gates,
                )
            raise LocalRuntimeError("Model startup timed out; no inference was submitted")
        except BaseException:
            _terminate_owned(state, 5)
            state["status"] = "stopped"
            _write_state(directory, state)
            raise


def _targets(
    *, approved=False, executable=None, gguf=None, executable_sha256=None, gguf_sha256=None,
):
    targets = []
    for model, label in (("nano", "Nemotron 3 Nano 4B"), ("lightning", "Lightning Q4_0")):
        blockers = []
        if not approved:
            blockers.append("Explicit approval of exact files and execution is missing")
        try:
            if gguf is None or Path(gguf).name != MODELS[model]["filename"] or (
                gguf_sha256 != MODELS[model]["sha256"]
            ):
                raise LocalRuntimeError(f"Selected cached weights are not the pinned {label}")
            if model == "lightning":
                trusted_lightning_file(gguf, gguf_sha256)
            else:
                trusted_file(gguf, gguf_sha256)
            trusted_file(executable, executable_sha256, binary=True)
            if model == "lightning":
                blockers.append("Post-reboot stage confirmation and fresh 28 GiB preconditions required")
        except LocalRuntimeError as error:
            blockers.append(str(error))
        except OSError:
            blockers.append("Cached llama assets cannot be verified")
        targets.append({
            "id": model, "label": label, "ready": not blockers,
            "blockers": blockers, "reason": "; ".join(blockers),
        })
    reason = "Exact Foundry fallback variant, registered EP, cache path and ownership unapproved"
    targets.append({
        "id": "foundrylocal", "label": "Foundry Local fallback", "ready": False,
        "blockers": [reason], "reason": reason,
    })
    return targets


def local_llm(
    action: str, model: str = "nano", *, approved: bool = False,
    executable: Path | str | None = None, gguf: Path | str | None = None,
    executable_sha256: str | None = None, gguf_sha256: str | None = None,
    data_dir: Path | str | None = None, timeout_seconds: int = 30,
    diagnostic_shared_growth: bool = False,
    post_reboot_stage_ready: bool = False,
) -> dict:
    configuration = {
        "approved": approved, "executable": executable, "gguf": gguf,
        "executable_sha256": executable_sha256, "gguf_sha256": gguf_sha256,
    }
    result = _local_llm(
        action, model, **configuration, data_dir=data_dir, timeout_seconds=timeout_seconds,
        diagnostic_shared_growth=diagnostic_shared_growth,
        post_reboot_stage_ready=post_reboot_stage_ready,
    )
    result["targets"] = _targets(**configuration)
    result["status"] = result["readiness"].lower()
    return result


class LocalModelController:
    """Console adapter; an approval/configuration must be supplied by the human CLI."""

    def __init__(self, *, approved: bool = False, **configuration):
        self.approved = approved
        self.configuration = configuration
        self._owned_process = None

    async def status(self) -> dict:
        return await asyncio.to_thread(
            local_llm, "status", approved=self.approved, **self.configuration
        )

    async def start(self, model_id: str = "nano") -> dict:
        work = asyncio.create_task(asyncio.to_thread(
            local_llm, "start", model_id, approved=self.approved, **self.configuration
        ))
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            result = await work
            if result.get("readiness") == "READY":
                self._owned_process = result.get("process_identity")
                await self.stop()
            raise
        if result.get("readiness") == "READY":
            self._owned_process = result.get("process_identity")
        return result

    async def stop(self) -> dict:
        if self._owned_process is None:
            return {**_result("STOPPED", "No process was started by this controller"),
                    "status": "stopped"}
        work = asyncio.create_task(asyncio.to_thread(
            _local_llm, "stop", data_dir=self.configuration.get("data_dir"),
            expected_identity=self._owned_process,
        ))
        try:
            result = await asyncio.shield(work)
        except asyncio.CancelledError:
            result = await work
            if result.get("readiness") == "STOPPED":
                self._owned_process = None
            raise
        if result.get("readiness") == "STOPPED":
            self._owned_process = None
        result["status"] = result["readiness"].lower()
        return result
