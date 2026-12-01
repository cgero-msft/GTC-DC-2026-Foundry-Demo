"""Explicit, isolated acquisition/attachment for Foundry Local SDK 2.1.

Approved acquisition requires freshly observed adapters down before and after
the documented SDK constructor. Constructor-internal offline behavior is LIVE
UNVERIFIED; telemetry configuration is not an offline guarantee.

EP registration belongs to the live manager, not the disk cache. Explicit
initialization with prepared provider pins and the pinned setup authority
permits the public registration helper only after cache/package verification
and fresh adapters-down observations. Its offline internals remain unverified.

SDK contracts were inspected locally and against the published v2.1.0 sources:
https://github.com/microsoft/Foundry-Local/tree/v2.1.0/sdk_v2/python/src/foundry_local_sdk
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import weakref
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .isolation import read_adapters
from .metrics import memory_gates, read_memory, sample_idle_memory, sample_loaded_idle_memory
from .model_manager import (
    MODELS,
    ROOT,
    LocalModelController,
    LocalRuntimeError,
    _port_available,
    _process_info,
    safe_output_path,
    trusted_file,
)
from .voice import ASR_ALIAS, SDK_VERSION, FoundryLocalAudioProvider, VoiceAdapter

SPEECH_EP = "CUDAExecutionProvider"
FALLBACK_EP = "NvTensorRTRTXExecutionProvider"
SERVICE_URL = "http://127.0.0.1:8001"
CUDA_BUNDLE = "cuda-ep-win-arm64-cuda-13.4.1-ort-1.30.0-genai-0.17.1-20260929-052736"
# SDK 2.1.0 cuda_ep_manifest.cc, WindowsArm64Manifest: the entire reuse branch.
_CUDA_FILES = {
    "cublas64_13.dll": "80b322ce3fe77d1c6c0348e30a31c5f2682da4197680177a179af69275b57997",
    "cublasLt64_13.dll": "d13048a5f17deeb1a051189c0d5ac898cdf398c6dfca62d100c6eb39329a1d80",
    "cudart64_13.dll": "32504bd5f424a4e73d3bb5ecc69f018538ae371efa0210bd33e88c7c78b9dca7",
    "cudnn64_9.dll": "247cecbb33132c829c6ed328b7dd34d077a27d0f0fb0ee0b56469ec6bdfd1c17",
    "cudnn_adv64_9.dll": "b624590960a3ce3ac7c3a5fc683912dbd9ba9de20fa1af52db4485c435c78375",
    "cudnn_engines_precompiled64_9.dll":
        "c3be7f8a9091865b7fc94ddd69e62024338d42a188633729e4520244b072da2d",
    "cudnn_engines_runtime_compiled64_9.dll":
        "bd558d60e1dbeeeee8f59dfec8bd5ce992876f923e2f19f7ef03a4a7e110a89a",
    "cudnn_graph64_9.dll": "8f568df300b0733abe2cb35ea6bfcc40d2330db005ab9ebba96d008f6bc0b568",
    "cudnn_heuristic64_9.dll": "59d5aad876ab55d30194f36d3f2c5ff90eeaeed502b256c83ed3d6082030f58d",
    "cudnn_ops64_9.dll": "c9e0ec0e0a4e659393e15897ed1f6e5bac677e0c0fe7e12290f0386f19477b6b",
    "onnxruntime-genai-cuda.dll":
        "5e981d380223579a2934050fac37213867a6b40614af3f420e7868fdcb6560ab",
    "onnxruntime_providers_cuda.dll":
        "7bc956d2d661d0564dbef5729a1bfe57fc32195bf1567e68f31e1ac82a6773c3",
}
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,255}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_ATTACHMENT_LOCK = threading.Lock()
_ATTACHMENTS = weakref.WeakKeyDictionary()
_RETAINED_RUNTIMES = set()
_MISSING_MANAGER = (
    "An initialized manager or explicit manager-initialization approval is required; "
    "no manager, service, EP or model was initialized."
)


def configured_local_model(*, fallback_model: str | None = None) -> str:
    """Resolve existing local settings without loading or approving a model.

    An unset backend/model retains Nano. Foundry uses the native configuration's
    pinned fallback variant; llama.cpp requires an exact manager-owned alias.
    """
    backend = os.environ.get("LOCAL_LLM_BACKEND", "llamacpp")
    alias = os.environ.get("LOCAL_LLM_MODEL")
    if backend == "foundrylocal":
        if fallback_model is not None and alias is not None and alias != fallback_model:
            raise LocalRuntimeError("LOCAL_LLM_MODEL must match the pinned Foundry fallback variant")
        return "foundrylocal"
    if backend != "llamacpp":
        raise LocalRuntimeError("LOCAL_LLM_BACKEND must be llamacpp or foundrylocal")
    if alias is None:
        return "nano"
    for model_id, pin in MODELS.items():
        if alias == pin["alias"]:
            return model_id
    raise LocalRuntimeError("LOCAL_LLM_MODEL must match a pinned llama.cpp model alias")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise LocalRuntimeError("Duplicate native configuration fields are not supported")
        result[key] = value
    return result


def _keys(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise LocalRuntimeError("Native configuration has missing or unsupported fields")


def _directory(value) -> Path:
    if not isinstance(value, (str, Path)):
        raise LocalRuntimeError("Native paths must be explicit OUTPUTS paths")
    path = safe_output_path(value)
    if not path.is_dir():
        raise LocalRuntimeError("Native configuration requires preexisting OUTPUTS directories")
    return path


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


@dataclass(frozen=True)
class NativeModelPin:
    variant_id: str
    directory: Path
    sha256: str

    def __post_init__(self):
        if (
            not isinstance(self.variant_id, str) or not _IDENTIFIER.fullmatch(self.variant_id)
            or not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256)
        ):
            raise LocalRuntimeError("An exact model variant ID and approved SHA-256 are required")
        object.__setattr__(self, "directory", _directory(self.directory))

    @classmethod
    def from_mapping(cls, value):
        _keys(value, {"variant_id", "directory", "sha256"})
        return cls(**value)


def _provider_path(value) -> Path:
    """Read-only OS package paths are the sole non-OUTPUTS asset exception."""
    if not isinstance(value, (str, Path)):
        raise LocalRuntimeError("An explicit local prepared-provider path is required")
    path = Path(value)
    if (
        not path.is_absolute() or path.parent == path or ".." in path.parts
        or path.drive.startswith("\\") or any(":" in part for part in path.parts[1:])
    ):
        raise LocalRuntimeError("Prepared-provider paths must be local, without traversal or ADS")
    for component in (path, *path.parents):
        if component.is_symlink() or component.is_junction():
            raise LocalRuntimeError("Linked prepared-provider paths are not approved")
    return path.resolve()


@dataclass(frozen=True)
class NativeProviderPin:
    directory: Path
    sha256: str
    version: str
    library: str
    package_family: str | None = None
    library_sha256: str | None = None

    def __post_init__(self):
        if (
            not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256)
            or not isinstance(self.version, str) or not _IDENTIFIER.fullmatch(self.version)
            or not isinstance(self.library, str) or not self.library
            or Path(self.library).anchor
            or any(part in {"", ".", ".."} for part in self.library.replace("/", "\\").split("\\"))
            or ":" in self.library
            or (self.package_family is not None and (
                not isinstance(self.package_family, str)
                or not _IDENTIFIER.fullmatch(self.package_family)
            ))
            or (self.library_sha256 is not None and (
                not isinstance(self.library_sha256, str)
                or not _SHA256.fullmatch(self.library_sha256)
            ))
        ):
            raise LocalRuntimeError("Exact prepared-provider version, library and SHA-256 are required")
        path = _provider_path(self.directory)
        if not path.is_dir():
            raise LocalRuntimeError("Prepared-provider directory is missing")
        object.__setattr__(self, "directory", path)

    @classmethod
    def from_mapping(cls, value):
        _keys(
            value, {"directory", "sha256", "version", "library"},
            {"package_family", "library_sha256"},
        )
        return cls(**value)


@dataclass(frozen=True)
class NativeWindowsPackagePin:
    """Installed MSIX identity is distinct from the post-registration C identity."""

    name: str
    full_name: str
    family: str
    version: str
    architecture: str
    publisher: str
    publisher_id: str
    signature_kind: str
    directory: Path
    sha256: str

    def __post_init__(self):
        if (
            any(
                not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
                for value in (self.name, self.full_name, self.family, self.publisher_id)
            )
            or not isinstance(self.version, str)
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", self.version)
            or self.architecture != "Arm64"
            or not isinstance(self.publisher, str) or not 1 <= len(self.publisher) <= 1024
            or any(ord(char) < 32 for char in self.publisher)
            or self.signature_kind not in {"Developer", "Enterprise", "Store", "System"}
            or not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256)
        ):
            raise LocalRuntimeError("Exact signed installed Windows package pins are required")
        directory = _provider_path(self.directory)
        if not directory.is_dir():
            raise LocalRuntimeError("Pinned installed Windows package directory is missing")
        object.__setattr__(self, "directory", directory)

    @classmethod
    def from_mapping(cls, value):
        _keys(value, {
            "name", "full_name", "family", "version", "architecture", "publisher",
            "publisher_id", "signature_kind", "directory", "sha256",
        })
        return cls(**value)


@dataclass(frozen=True)
class NativeProviderConfig:
    authority_file: Path
    authority_sha256: str
    cuda: NativeProviderPin
    tensorrt: NativeProviderPin
    winml_package: NativeWindowsPackagePin

    def __post_init__(self):
        if (
            not isinstance(self.authority_sha256, str)
            or not _SHA256.fullmatch(self.authority_sha256)
            or not isinstance(self.cuda, NativeProviderPin)
            or not isinstance(self.tensorrt, NativeProviderPin)
            or self.cuda.version != CUDA_BUNDLE
            or self.cuda.library != "onnxruntime_providers_cuda.dll"
            or self.cuda.package_family is not None or not self.tensorrt.package_family
            or not self.tensorrt.library_sha256
            or self.tensorrt.library != "onnxruntime_providers_nv_tensorrt_rtx.dll"
            or not isinstance(self.winml_package, NativeWindowsPackagePin)
            or self.tensorrt.package_family != self.winml_package.family
            or not self.tensorrt.directory.is_relative_to(self.winml_package.directory)
            or self.tensorrt.directory == self.winml_package.directory
        ):
            raise LocalRuntimeError("Pinned setup authority, CUDA bundle and WinML package are required")
        object.__setattr__(
            self, "authority_file", safe_output_path(self.authority_file, must_exist=True),
        )
        _directory(self.cuda.directory)

    @classmethod
    def from_mapping(cls, value):
        _keys(value, {"authority_file", "authority_sha256", "cuda", "tensorrt", "winml_package"})
        return cls(
            authority_file=value["authority_file"], authority_sha256=value["authority_sha256"],
            cuda=NativeProviderPin.from_mapping(value["cuda"]),
            tensorrt=NativeProviderPin.from_mapping(value["tensorrt"]),
            winml_package=NativeWindowsPackagePin.from_mapping(value["winml_package"]),
        )


@dataclass(frozen=True)
class NativeRuntimeConfig:
    """Existing OUTPUTS paths, except an explicitly pinned WinML OS package.

    ``sha256`` is ``directory_sha256(directory)`` over the complete cached
    variant, including prebuilt engines. It is not a guessed catalogue digest.
    Configuring a pin does not accept a model licence or approve a load.
    """

    cache_root: Path
    app_data_dir: Path
    logs_dir: Path
    state_dir: Path
    snapshot_dir: Path
    outbox_dir: Path
    speech: NativeModelPin
    fallback: NativeModelPin
    service_url: str = SERVICE_URL
    llama: dict = field(default_factory=dict, repr=False)
    providers: NativeProviderConfig | None = None

    def __post_init__(self):
        names = ("cache_root", "app_data_dir", "logs_dir", "state_dir", "snapshot_dir", "outbox_dir")
        directories = {name: _directory(getattr(self, name)) for name in names}
        for name, path in directories.items():
            object.__setattr__(self, name, path)
            if any(_overlap(path, ROOT / protected) for protected in ("src", "scripts", "tests", "docs")):
                raise LocalRuntimeError("Native runtime paths must not overlap source directories")
        for index, name in enumerate(names):
            if any(_overlap(directories[name], directories[other]) for other in names[index + 1:]):
                raise LocalRuntimeError("Cache, state, logs, snapshot and outbox must be disjoint")
        if not isinstance(self.speech, NativeModelPin) or not isinstance(self.fallback, NativeModelPin):
            raise LocalRuntimeError("Exact speech and fallback variant pins are required")
        if (
            self.speech.variant_id == self.fallback.variant_id
            or _overlap(self.speech.directory, self.fallback.directory)
            or any(
                not pin.directory.is_relative_to(self.cache_root)
                or pin.directory == self.cache_root
                for pin in (self.speech, self.fallback)
            )
        ):
            raise LocalRuntimeError("Distinct pinned variant directories must be inside the cache")
        if self.service_url != SERVICE_URL:
            raise LocalRuntimeError("Native service is restricted to fixed loopback port 8001")
        _keys(self.llama, set(), {"executable", "executable_sha256", "gguf", "gguf_sha256"})
        if self.llama and set(self.llama) != {"executable", "executable_sha256", "gguf", "gguf_sha256"}:
            raise LocalRuntimeError("All four trusted llama file settings must be supplied together")
        for name in ("executable", "gguf"):
            if self.llama:
                path = safe_output_path(self.llama[name], must_exist=True)
                if any(_overlap(path, directories[key]) for key in ("snapshot_dir", "outbox_dir")):
                    raise LocalRuntimeError("Llama assets must not overlap snapshot or outbox")
        object.__setattr__(self, "llama", dict(self.llama))
        if self.providers is not None:
            if not isinstance(self.providers, NativeProviderConfig):
                raise LocalRuntimeError("Validated prepared-provider configuration is required")
            bundles = self.app_data_dir / "ep" / "cuda-ep" / "bundles"
            directory = self.providers.cuda.directory
            if directory.name != "bin" or directory.parent.parent != bundles:
                raise LocalRuntimeError("CUDA providers must use this app's prepared bundle generation")

    @classmethod
    def from_file(cls, value):
        path = safe_output_path(value, must_exist=True)
        try:
            if path.stat().st_size > 32_768:
                raise ValueError
            config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
            _keys(config, {
                "schema_version", "cache_root", "app_data_dir", "logs_dir", "state_dir",
                "snapshot_dir", "outbox_dir", "speech", "fallback",
            }, {"service_url", "llama", "providers"})
            version = config.pop("schema_version")
            if type(version) is not int or version != 1:
                raise ValueError
            config["speech"] = NativeModelPin.from_mapping(config["speech"])
            config["fallback"] = NativeModelPin.from_mapping(config["fallback"])
            if "providers" in config:
                config["providers"] = NativeProviderConfig.from_mapping(config["providers"])
            return cls(**config)
        except (OSError, ValueError, TypeError, KeyError):
            raise LocalRuntimeError("Native configuration is invalid; no runtime action was taken") from None


def directory_sha256(value: Path | str) -> str:
    """SHA-256 of canonical JSON [[relative Windows path, size, file SHA-256],...].

    Sorted ordinally by relative path, UTF-8, ensure_ascii=True, separators=(',',':').
    No links, junctions, hard-linked files or unlisted assets are accepted.
    Computing this digest reads assets only; it never creates a manifest.
    """
    return _directory_digest(_directory(value), safe_output_path)


def provider_directory_sha256(value: Path | str) -> str:
    """Same canonical digest for an OS provider package, allowing OS hardlinks.

    Read-only: never imports WinML, registers providers or changes package ACLs.
    Runtime callers first match this root to Windows installed-package inventory.
    """
    root = _provider_path(value)
    if not root.is_dir():
        raise LocalRuntimeError("Prepared-provider package directory is missing")
    return _directory_digest(root, _provider_path, allow_hardlinks=True)


def _directory_digest(root, validate_path, *, allow_hardlinks=False):
    rows = []

    def unreadable(_error):
        raise LocalRuntimeError("Native model asset inventory contains an unreadable directory")

    for directory, children, files in os.walk(root, followlinks=False, onerror=unreadable):
        for name in children:
            validate_path(Path(directory) / name)
        for name in files:
            path = validate_path(Path(directory) / name)
            if not path.is_file() or (not allow_hardlinks and path.stat().st_nlink != 1):
                raise LocalRuntimeError("Linked model assets are not approved")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            rows.append([str(path.relative_to(root)), path.stat().st_size, digest])
            if len(rows) > 65_536:
                raise LocalRuntimeError("Native model asset inventory exceeds the configured bound")
    if not rows:
        raise LocalRuntimeError("Pinned model assets are empty")
    payload = json.dumps(sorted(rows), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _verify_native_abi():
    if os.name != "nt" or sysconfig.get_platform().casefold().replace("_", "-") != "win-arm64":
        raise LocalRuntimeError("Native Foundry runtime requires Windows ARM64 Python")
    if sys.version_info[:3] != (3, 13, 17):
        raise LocalRuntimeError("The verified native binding requires Python 3.13.17")
    if importlib.metadata.version("foundry-local-sdk") != SDK_VERSION:
        raise LocalRuntimeError("The verified native binding requires foundry-local-sdk==2.1.0")


def _identity(model):
    info = model.info
    runtime = info.runtime
    identifier, alias = model.id, model.alias
    if any(not isinstance(value, str) or not _IDENTIFIER.fullmatch(value) for value in (identifier, alias)):
        raise LocalRuntimeError("Native model identity metadata is invalid")
    provider = runtime.execution_provider if runtime is not None else None
    if provider is not None and (
        not isinstance(provider, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", provider)
    ):
        raise LocalRuntimeError("Native execution-provider metadata is invalid")
    device = runtime.device_type if runtime is not None else None
    device = getattr(device, "value", device)
    return {
        "id": identifier, "alias": alias, "provider": provider,
        "device_type": device if device in {"CPU", "GPU", "NPU"} else None,
        "cached": model.is_cached is True, "loaded": model.is_loaded is True,
        "supports_tool_calling": model.supports_tool_calling,
    }


def _windows_json(script):
    shell = shutil.which("powershell.exe") if os.name == "nt" else None
    if not shell:
        raise LocalRuntimeError("Read-only Windows package/module inventory is unavailable")
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop';"
             "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);" + script],
            check=True, capture_output=True, text=True, encoding="utf-8", timeout=8,
        )
        if len(result.stdout) > 65_536:
            raise ValueError
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) > 256:
            raise ValueError
        return rows
    except (OSError, ValueError, subprocess.SubprocessError):
        raise LocalRuntimeError("Read-only Windows package/module inventory could not be verified") from None


def _windows_package_inventory(name):
    """Current-user installed MSIX metadata, without activation or servicing."""
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise LocalRuntimeError("An exact installed Windows package name is required")
    rows = _windows_json(
        f"$rows=@(Get-AppxPackage -Name '{name}' -ErrorAction Stop|ForEach-Object{{"
        "@{name=[string]$_.Name;full_name=[string]$_.PackageFullName;"
        "family=[string]$_.PackageFamilyName;version=$_.Version.ToString();"
        "architecture=$_.Architecture.ToString();directory=[string]$_.InstallLocation;"
        "publisher=[string]$_.Publisher;publisher_id=[string]$_.PublisherId;"
        "signature_kind=$_.SignatureKind.ToString();status=$_.Status.ToString();"
        "development_mode=$_.IsDevelopmentMode;partially_staged=$_.IsPartiallyStaged}});"
        "ConvertTo-Json -InputObject $rows -Compress"
    )
    if len(rows) != 1 or not isinstance(rows[0], dict):
        raise LocalRuntimeError("Exactly one current-user installed WinML package is required")
    return {**rows[0], "source": "windows-get-appxpackage-current-user"}


def _provider_module_paths():
    """Observe only this process's actual registered TensorRT-RTX library."""
    return _windows_json(
        f"$rows=@(Get-Process -Id {os.getpid()} -Module -ErrorAction Stop|"
        "Where-Object{$_.ModuleName -eq 'onnxruntime_providers_nv_tensorrt_rtx.dll'}|"
        "ForEach-Object{[string]$_.FileName});ConvertTo-Json -InputObject $rows -Compress"
    )


def _winml_provider_state():
    """Read a FRESH public WinML C catalog after registration, never prepare.

    WinMLEpCatalog.h getters avoid depending on the WinMLEpInfo struct layout.
    Pre-registration identities can be empty, even on a handle later Ready.
    Catalog handles here are ours; no manager/ORT handles are accessed.
    """
    import ctypes as c

    dll = importlib.metadata.distribution("foundry-local-sdk").locate_file(
        r"foundry_local_sdk\_native\win-arm64\Microsoft.Windows.AI.MachineLearning.dll",
    )
    library = c.WinDLL(str(safe_output_path(dll, must_exist=True)))
    handle = c.c_void_p
    result = c.c_int32
    callback_type = c.WINFUNCTYPE(result, handle, handle, handle)
    library.WinMLEpCatalogCreate.argtypes = [c.POINTER(handle)]
    library.WinMLEpCatalogCreate.restype = result
    library.WinMLEpCatalogRelease.argtypes = [handle]
    library.WinMLEpCatalogRelease.restype = None
    library.WinMLEpCatalogEnumProviders.argtypes = [handle, callback_type, handle]
    library.WinMLEpCatalogEnumProviders.restype = result
    library.WinMLEpGetReadyState.argtypes = [handle, c.POINTER(result)]
    library.WinMLEpGetReadyState.restype = result
    for name in ("Name", "Version", "PackageFamilyName", "PackageRootPath", "LibraryPath"):
        size = getattr(library, f"WinMLEpGet{name}Size")
        size.argtypes, size.restype = [handle, c.POINTER(c.c_size_t)], result
        read = getattr(library, f"WinMLEpGet{name}")
        read.argtypes = [handle, c.c_size_t, c.POINTER(c.c_char), c.POINTER(c.c_size_t)]
        read.restype = result

    def text(ep, name, *, optional=False):
        size = c.c_size_t()
        if getattr(library, f"WinMLEpGet{name}Size")(ep, c.byref(size)) < 0 or not size.value:
            if optional:
                return None
            raise LocalRuntimeError(f"WinML installed-provider {name} metadata is unavailable")
        if size.value > 32_768:
            raise LocalRuntimeError("WinML installed-provider metadata exceeds its bound")
        buffer = c.create_string_buffer(size.value)
        used = c.c_size_t()
        if getattr(library, f"WinMLEpGet{name}")(ep, size.value, buffer, c.byref(used)) < 0:
            if optional:
                return None
            raise LocalRuntimeError(f"WinML installed-provider {name} metadata is unavailable")
        return buffer.value.decode("utf-8", errors="strict") or None

    rows, errors = [], []

    @callback_type
    def collect(ep, _info, _context):
        try:
            name = text(ep, "Name")
            if name == FALLBACK_EP:
                state = result()
                if library.WinMLEpGetReadyState(ep, c.byref(state)) < 0:
                    raise LocalRuntimeError("WinML provider presence cannot be verified")
                rows.append({
                    "name": name, "ready_state": state.value, "version": text(ep, "Version"),
                    "package_family": text(ep, "PackageFamilyName"),
                    "directory": text(ep, "PackageRootPath"),
                    "library": text(ep, "LibraryPath", optional=state.value == 1),
                })
            return 1
        except LocalRuntimeError as error:
            errors.append(str(error))
            return 0
        except Exception:  # noqa: BLE001 - never propagate Python errors through a C callback.
            errors.append("WinML provider metadata could not be decoded")
            return 0

    catalog = handle()
    if library.WinMLEpCatalogCreate(c.byref(catalog)) < 0 or not catalog.value:
        raise LocalRuntimeError("Read-only WinML provider catalog is unavailable")
    try:
        status = library.WinMLEpCatalogEnumProviders(catalog, collect, None)
        if errors:
            raise LocalRuntimeError(errors[0])
        if status < 0 or len(rows) != 1:
            raise LocalRuntimeError(
                "Exactly one installed TensorRT-RTX WinML provider is required "
                f"(observed {len(rows)}; catalog status 0x{status & 0xFFFFFFFF:08X})"
            )
        return rows[0]
    finally:
        library.WinMLEpCatalogRelease(catalog)


class NativeRuntime:
    """Own only loads, web service and llama process started by this instance.

    A supplied manager remains the embedding setup owner's resource; its
    owner must not change its models/service while this attachment is active. It is
    never closed here. Only a manager constructed by this runtime is closed.
    Existing services or loaded models are never adopted for cleanup. Neither
    runtime construction nor default status touches native SDK APIs.

    Native work defaults to a 30-second deadline and one-second cancellation
    grace. A stuck call quarantines this object and retains its live resources;
    cleanup raises instead of closing pointers still in use. The host must
    retain that quarantine until completion or operator-directed process
    recovery. Safe/bounded SDK atexit or native-library finalization after a
    stuck C call is not claimed.
    """

    def __init__(
        self, config=None, *, manager=None, llama_controller=None,
        attach_approved=False, model_load_approved=False, service_start_approved=False,
        offline_confirmed=False, capture_approved=False, playback_approved=False, sdk=None,
        port_available=None, initialize_approved=False, adapter_reader=None,
        operation_timeout_seconds=30.0, cancellation_grace_seconds=1.0,
        post_reboot_stage_ready=False,
    ):
        for flag in (
            attach_approved, model_load_approved, service_start_approved,
            offline_confirmed, capture_approved, playback_approved,
            initialize_approved,
            post_reboot_stage_ready,
        ):
            if type(flag) is not bool:
                raise LocalRuntimeError("Native operation approvals must be explicit booleans")
        if config is not None and not isinstance(config, NativeRuntimeConfig):
            raise LocalRuntimeError("A validated NativeRuntimeConfig is required")
        if (
            type(operation_timeout_seconds) not in {int, float}
            or not 0 < operation_timeout_seconds <= 300
            or type(cancellation_grace_seconds) not in {int, float}
            or not 0 <= cancellation_grace_seconds <= 5
        ):
            raise LocalRuntimeError("Native operation and cancellation waits must be bounded")
        self.config = config
        self.manager = manager
        self._sdk = sdk
        self.initialize_approved = initialize_approved
        self.post_reboot_stage_ready = post_reboot_stage_ready
        self._manager_owned = False
        self._acquisition_uncertain = False
        self.acquisition_observation = None
        self.provider_registration_observation = None
        self._read_adapters = adapter_reader or read_adapters
        self._operation_timeout = operation_timeout_seconds
        self._cancellation_grace = cancellation_grace_seconds
        self._pending_work = None
        self._pending_thread = None
        self._operation_abort = threading.Event()
        self._fault = ""
        self._cleaning = False
        self.attach_approved = attach_approved
        self.model_load_approved = model_load_approved
        self.service_start_approved = service_start_approved
        self.offline_confirmed = offline_confirmed
        self.llama = llama_controller
        self._port_available = port_available or _port_available
        self._provider = FoundryLocalAudioProvider()
        self.voice_adapter = VoiceAdapter(
            self._provider, capture_approved=capture_approved, playback_approved=playback_approved,
        )
        self.model_controller = self
        self.idle_baseline = None
        self.idle_observation = None
        self.loaded_idle_baseline = None
        self.load_memory_observations = []
        self._attached = False
        self._leased = False
        self._closed = False
        self._models = {}
        self._catalogs = []
        self._owned_models = []
        self._service_owned = False
        self._service_urls = None
        self._service_uncertain = False
        self._llama_owned = False
        self._current = None
        self._primary_idle_confirmed = False
        self._environment = {}
        self._cleanup_models = {}
        self._cleanup_services = []
        self._cleanup_llama = None
        self._closed_manager_ref = None
        self._manager_close_completed_ns = None
        self._lock = asyncio.Lock()
        self._reason = self._attachment_blocker()

    def _attachment_blocker(self):
        if not self.attach_approved:
            return "Explicit approval to attach the native runtime is missing"
        if self.config is None:
            return "An explicit validated native configuration is required"
        if self.manager is None and not self.initialize_approved:
            return _MISSING_MANAGER
        if self.manager is not None and not self.offline_confirmed:
            return "The initialized manager's offline isolation has not been confirmed"
        return ""

    def _claim_manager(self):
        with _ATTACHMENT_LOCK:
            owner = _ATTACHMENTS.get(self.manager)
            if owner is not None and owner() is not None and owner() is not self:
                raise LocalRuntimeError("Initialized native manager already has an active attachment")
            _ATTACHMENTS[self.manager] = weakref.ref(self)
            self._leased = True

    def _release_manager(self):
        if self._leased:
            with _ATTACHMENT_LOCK:
                owner = _ATTACHMENTS.get(self.manager)
                if owner is not None and owner() is self:
                    del _ATTACHMENTS[self.manager]
                self._leased = False

    def _quarantine(self, reason):
        self._fault = reason
        self._reason = reason
        self._operation_abort.set()
        self._provider.model = None
        self._provider.offline_confirmed = False
        _RETAINED_RUNTIMES.add(self)

    def _clear_work(self, work):
        if self._pending_work is work and work.done():
            self._pending_work = None
            self._pending_thread = None

    def _check_abort(self):
        if self._operation_abort.is_set():
            raise LocalRuntimeError("Native operation was abandoned; retained resources need cleanup")

    async def _worker(self, operation, *, rollback=False):
        if self._pending_work is not None and not self._pending_work.done():
            raise LocalRuntimeError("Native worker is still running; live resources were retained")
        if self._fault and not self._cleaning:
            raise LocalRuntimeError(self._fault)
        work = Future()
        self._pending_work = work
        self._operation_abort.clear()

        def execute():
            try:
                work.set_result(operation())
            except BaseException as error:  # noqa: BLE001 - forward cancellation to the owning future.
                work.set_exception(error)

        # A stuck C call cannot be killed safely. Do not put it in asyncio's
        # default executor, whose shutdown would wait for the abandoned call.
        thread = threading.Thread(target=execute, name="field-native-operation", daemon=True)
        self._pending_thread = thread
        thread.start()
        pending = asyncio.wrap_future(work)
        pending.add_done_callback(lambda item: None if item.cancelled() else item.exception())
        try:
            return await asyncio.wait_for(asyncio.shield(pending), self._operation_timeout)
        except asyncio.CancelledError:
            self._operation_abort.set()
            try:
                await asyncio.wait_for(asyncio.shield(pending), self._cancellation_grace)
            except TimeoutError:
                self._quarantine("Native cancellation timed out; worker/resources retained; reuse blocked")
            except asyncio.CancelledError:
                self._quarantine("Native cancellation interrupted; worker/resources retained; reuse blocked")
                raise
            except Exception:  # noqa: BLE001 - retain ownership after private backend failures.
                self._reason = "Cancelled native operation finished with a private backend error"
            if work.done() and rollback and not self._fault:
                self._clear_work(work)
                await self._worker(self._unload_owned)
            raise
        except TimeoutError:
            self._quarantine("Native operation timed out; worker/resources retained; reuse blocked")
            raise LocalRuntimeError(self._fault) from None
        except LocalRuntimeError:
            raise
        except Exception:  # noqa: BLE001 - sanitize backend errors, preserving the cleanup obligation.
            raise LocalRuntimeError("Native operation failed; resource cleanup must be verified") from None
        finally:
            self._clear_work(work)

    def _isolation_observation(self):
        started = time.perf_counter_ns()
        value = self._read_adapters()
        completed = time.perf_counter_ns()
        rows = value.get("adapters") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict) or value.get("source") != "windows-get-netadapter"
            or value.get("ready") is not True or not isinstance(rows, list) or not rows
            or any(
                not isinstance(row, dict) or not isinstance(row.get("admin_status"), str)
                or row["admin_status"].casefold() != "down" for row in rows
            )
            or type(value.get("sample_started_ns")) is not int
            or type(value.get("sample_completed_ns")) is not int
            or not started <= value["sample_started_ns"] <= value["sample_completed_ns"] <= completed
        ):
            raise LocalRuntimeError("Fresh complete all-adapters-down isolation could not be verified")
        return value

    def _acquire_manager(self):
        _verify_native_abi()
        if os.getenv("FOUNDRY_LOCAL_LIB_DIR") or os.getenv("FOUNDRY_LOCAL_CUDA_EP_LIBRARY"):
            raise LocalRuntimeError("Native SDK library overrides are not approved for acquisition")
        for pin in (self.config.speech, self.config.fallback):
            if directory_sha256(pin.directory) != pin.sha256:
                raise LocalRuntimeError("Cached native model assets differ from the approved SHA-256")
        before = self._isolation_observation()
        self._check_abort()
        self._sdk = self._sdk or importlib.import_module("foundry_local_sdk")
        if self._sdk.FoundryLocalManager.instance is not None:
            raise LocalRuntimeError("A preexisting native singleton cannot be adopted or closed")
        config = self._sdk.Configuration(
            app_name="contoso-field-agent",
            app_data_dir=str(self.config.app_data_dir),
            model_cache_dir=str(self.config.cache_root), logs_dir=str(self.config.logs_dir),
            web=self._sdk.Configuration.WebService(urls=self.config.service_url),
            disable_nonessential_telemetry=True,
        )
        self.acquisition_observation = {
            "source": "guarded-sdk-constructor", "status": "LIVE_UNVERIFIED",
            "before": before, "after": None, "memory_before_manager": read_memory(),
            "offline_internal_behavior_verified": False,
        }
        self._check_abort()
        try:
            manager = self._sdk.FoundryLocalManager(config)
        except Exception:  # noqa: BLE001 - a failed constructor may have created native resources.
            self._acquisition_uncertain = True
            self._quarantine("Native manager acquisition failed; creation/cleanup unverified; reuse blocked")
            raise LocalRuntimeError(self._fault) from None
        self.manager = manager
        self._manager_owned = True
        self._claim_manager()
        self._check_abort()
        self.acquisition_observation["after"] = self._isolation_observation()
        self.offline_confirmed = True

    def _execution_providers(self):
        eps = []
        for entry in self.manager.discover_eps():
            if not isinstance(entry.name, str) or not re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_]{0,127}", entry.name
            ):
                raise LocalRuntimeError("Discovered execution-provider identity is invalid")
            eps.append({"name": entry.name, "is_registered": entry.is_registered is True})
        return eps

    def _require_registered_providers(self, eps):
        registered = {ep["name"] for ep in eps if ep["is_registered"]}
        missing = [name for name in (SPEECH_EP, FALLBACK_EP) if name not in registered]
        if missing:
            raise LocalRuntimeError(
                "Manager-local execution-provider registration is missing: "
                + ", ".join(missing)
                + ". A prepared disk cache does not register EPs in a fresh SDK 2.1 manager. "
                "Explicit initialization with approved prepared-provider pins or a prepared live "
                "manager is required; registration/acquisition helpers were not called."
            )
        return registered

    def _provider_authority(self):
        setup = self.config.providers
        path = trusted_file(setup.authority_file, setup.authority_sha256)
        if path.stat().st_size > 32_768:
            raise LocalRuntimeError("Provider setup authority exceeds its bound")
        authority = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
        grants = authority.get("explicit_grants", {})
        if (
            authority.get("schema_version") != 1 or authority.get("phase") != 8
            or any(grants.get(name) is not True for name in (
                "cuda_terms", "cudnn_provider_terms", "tensorrt_rtx_and_winml_terms",
                "windows_ml_acquisition", "sdk_cache_maintenance",
            ))
        ):
            raise LocalRuntimeError("Explicit provider terms, registration and cache authority are missing")
        root = _directory(authority.get("layout", {}).get("root"))
        if (
            root.name != "stage8" or self.config.app_data_dir != root / "app-data"
            or not path.is_relative_to(root / "setup")
        ):
            raise LocalRuntimeError("Provider cache maintenance is restricted to the approved stage8 cache")

    def _prepared_cuda(self):
        pin = self.config.providers.cuda
        root = _directory(self.config.app_data_dir / "ep" / "cuda-ep")
        bundles, staging = _directory(root / "bundles"), _directory(root / "staging")
        generation = pin.directory.parent.name
        if not re.fullmatch(re.escape(CUDA_BUNDLE) + r"-[0-9a-f]{16}", generation):
            raise LocalRuntimeError("Prepared CUDA generation does not match SDK 2.1")
        active = safe_output_path(root / "active", must_exist=True)
        if (
            active.stat().st_size > 512 or active.stat().st_nlink != 1
            or active.read_text(encoding="utf-8").rstrip("\r\n ") != generation
            or {entry.name for entry in bundles.iterdir()} != {generation}
            or any(staging.iterdir())
            or {entry.name for entry in root.iterdir()} != {
                "active", "cuda-ep.lock", "bundles", "staging",
            }
        ):
            raise LocalRuntimeError("CUDA active marker or installer-owned cache layout has drifted")
        lock = safe_output_path(root / "cuda-ep.lock", must_exist=True)
        if lock.stat().st_nlink != 1:
            raise LocalRuntimeError("Linked CUDA installer lock files are not approved")
        actual, rows = {}, []
        for entry in pin.directory.iterdir():
            path = safe_output_path(entry, must_exist=True)
            if path.stat().st_nlink != 1:
                raise LocalRuntimeError("Linked CUDA provider assets are not approved")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            actual[path.name] = digest
            rows.append([path.name, path.stat().st_size, digest])
        payload = json.dumps(sorted(rows), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        if actual != _CUDA_FILES or digest != pin.sha256:
            raise LocalRuntimeError("Prepared CUDA files differ from SDK manifest or approved SHA-256")
        return {
            "directory": str(pin.directory), "sha256": digest, "version": pin.version,
            "library": str(pin.directory / pin.library), "generation": generation,
        }

    def _prepared_providers(self, *, registered=False, observation=None):
        self._check_abort()
        self._provider_authority()
        if os.getenv("FOUNDRY_LOCAL_LIB_DIR") or os.getenv("FOUNDRY_LOCAL_CUDA_EP_LIBRARY"):
            raise LocalRuntimeError("Native SDK library overrides are not approved for registration")
        cuda = self._prepared_cuda()
        snapshot = observation if observation is not None else {}
        snapshot["cuda"] = cuda
        pin = self.config.providers.tensorrt
        package = self.config.providers.winml_package
        installed = _windows_package_inventory(package.name)
        snapshot["winml_package"] = dict(installed)
        if (
            installed.get("name") != package.name or installed.get("family") != package.family
            or installed.get("signature_kind") not in {"Developer", "Enterprise", "Store", "System"}
            or installed.get("status") != "Ok" or installed.get("development_mode") is not False
            or installed.get("partially_staged") is not False
        ):
            raise LocalRuntimeError("A trusted, healthy installed WinML package is required")
        installed_directory = _provider_path(installed.get("directory"))
        package_digest = provider_directory_sha256(installed_directory)
        snapshot["winml_package"]["sha256"] = package_digest
        if (
            installed_directory != package.directory or package_digest != package.sha256
            or any(installed.get(name) != getattr(package, name) for name in (
                "full_name", "version", "architecture", "publisher", "publisher_id", "signature_kind",
            ))
        ):
            raise LocalRuntimeError("Installed WinML package identity, signature or payload has drifted")
        expected_library = _provider_path(pin.directory / pin.library)
        digest = provider_directory_sha256(pin.directory)
        if not expected_library.is_file():
            raise LocalRuntimeError("Prepared WinML provider library is missing")
        with expected_library.open("rb") as stream:
            library_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        snapshot["tensorrt"] = {
            "source": "verified-installed-package-payload",
            "directory": str(pin.directory), "sha256": digest,
            "library": str(expected_library), "library_sha256": library_digest,
        }
        if digest != pin.sha256 or library_digest != pin.library_sha256:
            raise LocalRuntimeError("Prepared WinML package differs from the approved SHA-256")
        if not registered:
            return snapshot

        # A retained pre-registration catalog can keep empty identity strings.
        observed = _winml_provider_state()
        snapshot["tensorrt"].update(observed)
        if (
            observed.get("name") != FALLBACK_EP or observed.get("ready_state") != 0
            or observed.get("version") != pin.version
            or observed.get("package_family") != pin.package_family
            or _provider_path(observed.get("directory")) != pin.directory
            or _provider_path(observed.get("library")) != expected_library
        ):
            raise LocalRuntimeError("Fresh registered WinML identity or selected library path has drifted")
        paths = _provider_module_paths()
        snapshot["tensorrt"]["loaded_module_paths"] = paths
        if len(paths) != 1 or _provider_path(paths[0]) != expected_library:
            raise LocalRuntimeError("Actual loaded WinML provider module path is not the prepared library")
        with _provider_path(paths[0]).open("rb") as stream:
            module_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        snapshot["tensorrt"]["loaded_module_sha256"] = module_digest
        if module_digest != pin.library_sha256:
            raise LocalRuntimeError("Actual loaded WinML provider module differs from the approved SHA-256")
        return snapshot

    def _ensure_registered_providers(self):
        eps = self._execution_providers()
        registered = {ep["name"] for ep in eps if ep["is_registered"]}
        names = [name for name in (SPEECH_EP, FALLBACK_EP) if name not in registered]
        if not names:
            return
        if not self._manager_owned or not self.initialize_approved or self.config.providers is None:
            self._require_registered_providers(eps)
        if not {SPEECH_EP, FALLBACK_EP} <= {ep["name"] for ep in eps}:
            raise LocalRuntimeError("Required exact native providers are not discoverable on this device")
        if self.provider_registration_observation is not None:
            raise LocalRuntimeError("Provider registration already attempted; a new explicit runtime is required")
        before = self._prepared_providers()
        isolation = self._isolation_observation()
        self._check_abort()
        observation = {
            "source": "guarded-sdk-public-provider-registration", "status": "IN_PROGRESS",
            "requested_names": list(names), "before": before, "after": None,
            "adapters_before": isolation, "adapters_after": None,
            "offline_internal_behavior_verified": False,
        }
        self.provider_registration_observation = observation
        try:
            result = self.manager.download_and_register_eps(names=list(names))
            self._check_abort()
            observation["adapters_after"] = self._isolation_observation()
            observation["after"] = {}
            self._prepared_providers(registered=True, observation=observation["after"])
            actual = self._execution_providers()
            observation["execution_providers_after"] = actual
            self._require_registered_providers(actual)
            if result.success is not True or result.failed_eps:
                raise LocalRuntimeError("Public provider registration did not report complete success")
            observation["status"] = "REGISTERED_OFFLINE_INTERNALS_UNVERIFIED"
        except BaseException:
            observation["status"] = "FAILED"
            raise

    def _native_inventory(self):
        self._check_abort()
        try:
            eps = self._execution_providers()
            self._require_registered_providers(eps)
            cached, loaded = {}, {}
            for catalog in self._catalogs:
                for model in catalog.get_cached_models():
                    cached[model.id] = _identity(model)
                for model in catalog.get_loaded_models():
                    loaded[model.id] = _identity(model)
            return {
                "readiness": "READY", "reason": "", "execution_providers": eps,
                "read_only": True,
                "source": "initialized-foundry-local-sdk",
                "cached_models": list(cached.values()), "loaded_models": list(loaded.values()),
                "speech": cached.get(self.config.speech.variant_id),
                "fallback": cached.get(self.config.fallback.variant_id),
                "service_url": self.config.service_url if self._service_owned else None,
                "offline_confirmed": self.offline_confirmed,
                "idle_observation": self.idle_observation,
                "acquisition": self.acquisition_observation,
                "provider_registration": deepcopy(self.provider_registration_observation),
                "ownership": {
                    "manager": self._manager_owned, "service": self._service_owned,
                    "loaded_model_ids": [model.id for model in self._owned_models],
                    "llama": self._llama_owned,
                },
            }
        except LocalRuntimeError:
            raise
        except Exception:  # noqa: BLE001 - sanitize private SDK inventory diagnostics.
            raise LocalRuntimeError("Native EP/cache/loaded inventory cannot be verified") from None

    def _validate_models(self, *, verify_digests=False):
        inventory = self._native_inventory()
        registered = {ep["name"] for ep in inventory["execution_providers"] if ep["is_registered"]}
        for name, expected_provider in (("speech", SPEECH_EP), ("fallback", FALLBACK_EP)):
            pin = getattr(self.config, name)
            row = inventory[name]
            if (
                row is None or row["id"] != pin.variant_id or not row["cached"]
                or row["provider"] != expected_provider or expected_provider not in registered
                or row["device_type"] != "GPU"
            ):
                raise LocalRuntimeError("Pinned cached GPU variants and registered EPs are not verified")
            if name == "speech" and row["alias"] != ASR_ALIAS:
                raise LocalRuntimeError("Pinned speech variant is not the required streaming ASR model")
            if name == "fallback" and row["supports_tool_calling"] is not True:
                raise LocalRuntimeError("Pinned TensorRT-RTX fallback is not explicitly tool-capable")
            matches = [
                model for catalog in self._catalogs for model in catalog.get_cached_models()
                if model.id == pin.variant_id
            ]
            if len(matches) != 1:
                raise LocalRuntimeError("Pinned model identity is missing or ambiguous across catalogs")
            model = matches[0]
            if _directory(model.get_path()) != pin.directory:
                raise LocalRuntimeError("Pinned cached model path differs from the approved variant")
            if verify_digests and directory_sha256(pin.directory) != pin.sha256:
                raise LocalRuntimeError("Cached native model assets differ from the approved SHA-256")
            self._models[name] = model
        self._provider.model = self._models["speech"]
        self._provider.cache_root = self.config.cache_root
        self._provider.registered_eps = frozenset(registered)
        self._provider.offline_confirmed = self.offline_confirmed
        self._provider._sdk = self._sdk
        return inventory

    def _attach(self):
        self._check_abort()
        _verify_native_abi()
        self._claim_manager()
        try:
            actual = self.manager.config
            for name in ("model_cache_dir", "app_data_dir", "logs_dir"):
                expected = self.config.cache_root if name == "model_cache_dir" else getattr(self.config, name)
                if _directory(getattr(actual, name)) != expected:
                    raise LocalRuntimeError("Initialized manager paths differ from the approved configuration")
            if (
                actual.web is None or actual.web.urls != self.config.service_url
                or actual.web.external_url is not None
                or self.manager.urls is not None
            ):
                raise LocalRuntimeError("Existing or differently bound native service cannot be adopted")
            self._ensure_registered_providers()
            self._sdk = self._sdk or importlib.import_module("foundry_local_sdk")
            self._catalogs = [
                self.manager.catalog, self.manager.get_catalog(self._sdk.CatalogType.LOCAL),
            ]
            inventory = self._validate_models(verify_digests=True)
            for name in ("executable", "gguf"):
                if self.config.llama:
                    trusted_file(
                        self.config.llama[name], self.config.llama[f"{name}_sha256"],
                        binary=name == "executable",
                    )
        except LocalRuntimeError:
            if not self._manager_owned:
                self._release_manager()
            raise
        except Exception:  # noqa: BLE001 - sanitize all SDK initialization-state diagnostics.
            if not self._manager_owned:
                self._release_manager()
            raise LocalRuntimeError("Initialized native manager configuration cannot be verified") from None
        self._attached = True
        self._reason = ""
        return inventory

    async def startup(self):
        """Explicitly acquire/attach and inspect; never load a model or start a service."""
        async with self._lock:
            if self._closed:
                raise LocalRuntimeError("Native runtime is closed")
            if self._fault:
                return self._blocked(self._fault)
            blocker = self._attachment_blocker()
            if blocker:
                self._reason = blocker
                return self._blocked(blocker)
            try:
                if self.manager is None:
                    await self._worker(self._acquire_manager)
                if not self._attached:
                    inventory = await self._worker(self._attach)
                    if self._manager_owned and inventory["loaded_models"]:
                        raise LocalRuntimeError("Owned manager unexpectedly preloaded models; startup blocked")
                return await self._worker(self._native_inventory)
            except BaseException:
                if self._manager_owned and not self._fault:
                    self._cleaning = True
                    try:
                        await self._worker(self._close_owned_manager)
                    finally:
                        self._cleaning = False
                raise

    def _blocked(self, reason):
        return {
            "readiness": "BLOCKED", "reason": reason, "current_model": None,
            "provider": None, "runtime": "foundrylocal", "targets": [],
            "execution_providers": [], "cached_models": [], "loaded_models": [],
            "speech": None, "fallback": None, "service_url": None,
            "offline_confirmed": self.offline_confirmed,
            "cleanup_required": bool(self._fault),
            "native_worker_running": (
                self._pending_work is not None and not self._pending_work.done()
            ),
        }

    async def inventory(self):
        async with self._lock:
            if self._fault:
                return self._blocked(self._fault)
            if not self._attached or self._closed:
                return self._blocked(self._reason or "Native runtime is not attached")
            return await self._worker(self._native_inventory)

    def _record_idle(self):
        if self.idle_baseline is None:
            before = self._native_inventory()
            started = time.monotonic_ns()
            self.idle_baseline = sample_idle_memory(reader=read_memory)
            self.idle_observation = {
                "source": "native-runtime-before-first-owned-load",
                "monotonic_ns": time.monotonic_ns(), "sample_started_ns": started,
                "loaded_models_before": before["loaded_models"],
                "before_any_model_load": (
                    not before["loaded_models"] and self._primary_idle_confirmed
                ),
                "primary_listener_absent": self._primary_idle_confirmed,
                "memory": self.idle_baseline,
                "memory_gates": memory_gates(self.idle_baseline, None, phase="load"),
            }
            if any(
                not memory_gates(sample, None, phase="load")["ready"]
                for sample in self.idle_baseline["raw_idle_samples"]
            ):
                raise LocalRuntimeError("Native pre-load hard memory gates are not satisfied")

    def _load(self, name):
        self._check_abort()
        model = self._models[name]
        if model.is_loaded:
            return
        self._record_idle()
        self._observe_native_load()
        self._owned_models.append(model)
        try:
            model.load()
        except Exception:  # noqa: BLE001 - native load errors are not public diagnostics.
            raise LocalRuntimeError("Native cached model load failed; no explicit download call was made") from None
        self._check_abort()
        if not model.is_loaded:
            raise LocalRuntimeError("Native model load did not establish the loaded identity")

    def _start_native(self, model_id):
        inventory = self._validate_models(verify_digests=True)
        speech_id = self.config.speech.variant_id
        allowed = {speech_id}
        if self._current == "foundrylocal":
            allowed.add(self.config.fallback.variant_id)
        if any(row["id"] not in allowed for row in inventory["loaded_models"]):
            raise LocalRuntimeError("Another native model is loaded; its owner must stop it explicitly")
        self._record_idle()
        self._load("speech")
        if model_id == "foundrylocal":
            self._load("fallback")
            if not self._service_owned:
                if self.manager.urls is not None:
                    raise LocalRuntimeError("Existing native web service is not owned; it was left alone")
                self._service_owned = True
                try:
                    self.manager.start_web_service()
                except Exception:  # noqa: BLE001 - native service errors may contain private data.
                    self._service_urls = (
                        list(self.manager.urls) if self.manager.urls is not None else None
                    )
                    self._service_uncertain = self._service_urls is None
                    raise LocalRuntimeError("Owned native loopback-service start failed") from None
                self._service_urls = list(self.manager.urls) if self.manager.urls is not None else None
                self._check_abort()
            if self.manager.urls != [self.config.service_url]:
                raise LocalRuntimeError("Owned native web service did not bind only to fixed loopback")
        self._observe_native_load()
        inventory = self._validate_models()
        if model_id == "foundrylocal":
            identity = _process_info(os.getpid())
            if identity is None:
                raise LocalRuntimeError("Native host process identity is unavailable")
            health_verified_at = datetime.now(UTC).isoformat()

            def observe(*, pid):
                return self._observe_native_load(creation=identity["creation"])

            if self.loaded_idle_baseline is not None:
                raise LocalRuntimeError("Native loaded-idle baseline already exists; stop first")
            self.loaded_idle_baseline = sample_loaded_idle_memory(
                pid=os.getpid(), creation=identity["creation"],
                health_verified_at=health_verified_at, reader=observe,
            )
            if not memory_gates(self.loaded_idle_baseline, self.loaded_idle_baseline)["ready"]:
                raise LocalRuntimeError("Native loaded-idle identity or memory is unverified")
        return inventory

    def _observe_native_load(self, *, creation=None):
        identity = _process_info(os.getpid())
        if identity is None or (creation is not None and identity["creation"] != creation):
            raise LocalRuntimeError("Native load host identity is unverified")
        current = self._native_memory(os.getpid(), identity["creation"])
        self.load_memory_observations.append(current)
        if not memory_gates(current, None, phase="load")["ready"]:
            raise LocalRuntimeError("Native model hard memory gates are not satisfied")
        return current

    def _native_memory(self, pid, creation):
        before = _process_info(pid)
        if before is None or before["creation"] != creation or pid != os.getpid():
            raise LocalRuntimeError("Native host process identity differs from loaded-idle")
        current = read_memory(pid=pid)
        current["process_identity_creation"] = creation
        if _process_info(pid) != before:
            raise LocalRuntimeError("Native host process changed during memory measurement")
        return current

    def _bind_environment(self, model_id):
        values = {
            "LOCAL_LLM_BASE_URL": (
                f"{self.config.service_url}/v1" if model_id == "foundrylocal"
                else "http://127.0.0.1:8000/v1"
            ),
            "LOCAL_LLM_MODEL": (
                self._models["fallback"].id if model_id == "foundrylocal" else MODELS[model_id]["alias"]
            ),
            "LOCAL_LLM_BACKEND": "foundrylocal" if model_id == "foundrylocal" else "llamacpp",
            "LOCAL_DATA_DIR": str(self.config.snapshot_dir),
            "OUTBOX_DIR": str(self.config.outbox_dir),
        }
        for key, value in values.items():
            original = self._environment.get(key, (os.environ.get(key), None))[0]
            self._environment[key] = (original, value)
            os.environ[key] = value

    def _restore_environment(self):
        for key, (original, selected) in self._environment.items():
            if os.environ.get(key) == selected:
                if original is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = original
        self._environment.clear()

    async def start(self, model_id=None):
        """Start the explicit manager ID, or resolve LOCAL_LLM_* when omitted."""
        async with self._lock:
            if self._fault:
                return self._blocked(self._fault)
            if not self._attached or self._closed:
                return self._blocked(self._reason or "Explicit native startup is required")
            if not self.model_load_approved:
                return self._blocked("Explicit cached-model load approval is missing")
            if model_id is None:
                try:
                    model_id = configured_local_model(fallback_model=self.config.fallback.variant_id)
                except LocalRuntimeError as error:
                    return self._blocked(str(error))
            if not isinstance(model_id, str) or model_id not in {*MODELS, "foundrylocal"}:
                return self._blocked("Expected a pinned local model ID or foundrylocal")
            if model_id == "lightning" and not self.post_reboot_stage_ready:
                return self._blocked("Lightning requires explicit post-reboot stage readiness")
            if model_id == "foundrylocal" and not self.service_start_approved:
                return self._blocked("Explicit native loopback-service start approval is missing")
            if self._current is not None:
                return self._blocked("Stop the current chat model explicitly before switching")
            if self.llama is None:
                self.llama = LocalModelController(
                    approved=self.model_load_approved, data_dir=self.config.state_dir,
                    post_reboot_stage_ready=self.post_reboot_stage_ready, **self.config.llama,
                )
            primary = await self.llama.status()
            if primary.get("pid") is not None or primary.get("readiness") == "READY":
                return self._blocked("Existing llama process must be stopped explicitly by its owner")
            if not await self._worker(self._port_available):
                return self._blocked("Loopback port 8000 is occupied; its existing owner was left alone")
            self._primary_idle_confirmed = True
            try:
                await self._worker(lambda: self._start_native(model_id), rollback=True)
                if model_id in MODELS:
                    launch = asyncio.create_task(self.llama.start(model_id))
                    try:
                        result = await asyncio.shield(launch)
                    except asyncio.CancelledError:
                        result = await launch
                        self._llama_owned = result.get("readiness") == "READY"
                        if self._llama_owned:
                            await self._stop_chat()
                        raise
                    if result.get("readiness") != "READY":
                        raise LocalRuntimeError(
                            "Approved local model start was not ready; no fallback was attempted"
                        )
                    self._llama_owned = True
                self._current = model_id
                self._bind_environment(model_id)
            except BaseException:
                if not self._fault:
                    await self._worker(self._unload_owned)
                raise
            return await self._status()

    def _stop_service(self):
        if self._service_owned:
            if self._service_uncertain:
                raise LocalRuntimeError(
                    "Native service start is incomplete; its setup owner must verify cleanup"
                )
            urls = self.manager.urls
            if urls is not None:
                if urls != self._service_urls:
                    raise LocalRuntimeError("Native service identity changed; existing service left alone")
                self.manager.stop_web_service()
                self._check_abort()
                if self.manager.urls is not None:
                    raise LocalRuntimeError("Owned native web-service stop is unverified")
            self._cleanup_services.append({
                "source": "owned-sdk-web-service-stop",
                "observed_monotonic_ns": time.monotonic_ns(),
                "requested_url": self.config.service_url,
                "urls_after": None if self.manager.urls is None else ["unverified-binding"],
            })
            self._service_owned = False
            self._service_urls = None

    def _unload_model(self, model):
        identifier = model.id
        before = model.is_loaded
        if before:
            model.unload()
        self._check_abort()
        after = model.is_loaded
        self._cleanup_models[identifier] = {
            "source": "owned-sdk-model-is-loaded",
            "observed_monotonic_ns": time.monotonic_ns(),
            "id": identifier, "loaded_before": before, "is_loaded": after,
            "manager_handle_present": (
                self.manager._native_manager is not None
                if hasattr(self.manager, "_native_manager") else None
            ),
        }
        if after:
            raise LocalRuntimeError("Owned native model unload is unverified")
        self._owned_models.remove(model)

    def _unload_owned(self):
        self._stop_service()
        for model in reversed(tuple(self._owned_models)):
            self._check_abort()
            self._unload_model(model)
        self.loaded_idle_baseline = None

    async def _stop_chat(self):
        if self._llama_owned:
            stopped = await self.llama.stop()
            self._cleanup_llama = {
                "source": "owned-controller-stop-result",
                "observed_monotonic_ns": time.monotonic_ns(),
                "readiness": stopped.get("readiness"),
                "owned_process_receipt_cleared": (
                    self.llama._owned_process is None
                    if hasattr(self.llama, "_owned_process") else None
                ),
            }
            if stopped.get("readiness") != "STOPPED":
                raise LocalRuntimeError("Owned llama stop is unverified; next model was not started")
            self._llama_owned = False
        if self._service_owned:
            await self._worker(self._stop_service)
        model = self._models.get("fallback")
        if model in self._owned_models:
            await self._worker(lambda: self._unload_model(model))
        self.loaded_idle_baseline = None
        self._current = None
        self._restore_environment()

    async def stop(self):
        async with self._lock:
            if self._fault:
                return self._blocked(self._fault)
            await self._stop_chat()
            return {"readiness": "STOPPED", "reason": "Only owned chat resources were stopped"}

    async def _status(self):
        if self._fault:
            return self._blocked(self._fault)
        if not self._attached or self._closed:
            return self._blocked(self._reason or "Native runtime is not attached")
        inventory = await self._worker(self._validate_models)
        blockers = [] if self.model_load_approved else ["Explicit cached-model load approval is missing"]
        targets = []
        for model_id, pin in MODELS.items():
            model_blockers = list(blockers)
            if self.llama is None:
                assets = self.config.llama
                if not assets or (
                    Path(assets["gguf"]).name != pin["filename"]
                    or assets["gguf_sha256"] != pin["sha256"]
                ):
                    model_blockers.append("Matching approved cached llama executable/weights are missing")
            if model_id == "lightning" and not self.post_reboot_stage_ready:
                model_blockers.append("Lightning requires explicit post-reboot stage readiness")
            targets.append({
                "id": model_id, "ready": not model_blockers, "blockers": model_blockers,
                "reason": "; ".join(model_blockers),
            })
        targets.append(
            {"id": "foundrylocal", "ready": not blockers and self.service_start_approved,
             "blockers": blockers + ([] if self.service_start_approved else ["Service approval missing"]),
             "reason": "; ".join(blockers) or (
                 "" if self.service_start_approved else "Service approval missing"
             )},
        )
        result = {**inventory, "targets": targets, "current_model": None, "provider": None,
                  "runtime": "foundrylocal", "readiness": "STOPPED",
                  "reason": "No native-controller-owned chat model is running",
                  "idle_baseline": self.idle_baseline, "idle_observation": self.idle_observation,
                  "loaded_idle_baseline": self.loaded_idle_baseline,
                  "load_memory_observations": list(self.load_memory_observations)}
        if self._current in MODELS:
            primary = await self.llama.status()
            result.update({
                key: primary.get(key) for key in
                ("readiness", "current_model", "provider", "runtime", "reason", "memory", "pid",
                 "gpu_offload", "process_identity", "diagnostic_only")
            })
            primary_memory = primary.get("memory") or {}
            current = primary_memory.get("current")
            baseline = None
            if isinstance(current, dict):
                baseline = primary_memory.get("baseline")
            else:
                current = read_memory()
            gates = memory_gates(current, baseline)
            gates["preload_baseline"] = primary_memory.get("preload_baseline")
            result["memory"] = gates
            if not gates["ready"]:
                result.update(readiness="BLOCKED", reason="; ".join(gates["reasons"]))
        elif self._current == "foundrylocal":
            model = inventory["fallback"]
            binding = (self.loaded_idle_baseline or {}).get("process_identity") or {}
            try:
                current = (
                    self._native_memory(binding["pid"], binding["creation"])
                    if binding else read_memory()
                )
            except LocalRuntimeError as error:
                result.update(readiness="BLOCKED", reason=str(error),
                              memory=memory_gates({}, self.loaded_idle_baseline))
                return result
            gates = memory_gates(current, self.loaded_idle_baseline)
            gates["preload_baseline"] = self.idle_baseline
            ready = model["loaded"] and self.manager.urls == [self.config.service_url] and gates["ready"]
            result.update(
                readiness="READY" if ready else "BLOCKED", current_model=model["id"],
                provider=model["provider"], memory=gates,
                reason="Owned cached TensorRT-RTX fallback is loaded" if ready
                else "Owned fallback load, service or memory is not ready",
            )
        return result

    async def status(self):
        async with self._lock:
            return await self._status()

    async def cleanup_observation(self):
        """Return observed resource facts without native queries or cleanup actions.

        Model loaded-state samples are taken before manager release, since SDK
        IModel queries require a live parent manager. Current handle/singleton
        and Python worker/ownership facts are sampled here. Missing SDK/controller
        fields remain None, not presumed successful. Callers evaluate the facts.
        """
        async with self._lock:
            closed_manager = self._closed_manager_ref
            manager = None
            if closed_manager is not None:
                manager = {
                    "source": "owned-manager-post-close-fields",
                    "close_completed_monotonic_ns": self._manager_close_completed_ns,
                    "sdk_singleton_is_same": (
                        self._sdk.FoundryLocalManager.instance is closed_manager
                    ),
                    "native_handle_released": (
                        closed_manager._native_manager is None
                        if hasattr(closed_manager, "_native_manager") else None
                    ),
                    "web_urls_after": (
                        None if closed_manager.urls is None else ["unverified-binding"]
                    ),
                }
            capture = self.voice_adapter._thread
            playback = self.voice_adapter._tts_thread
            return {
                "source": "native-runtime-cleanup-observation",
                "read_only": True, "observed_monotonic_ns": time.monotonic_ns(),
                "closed": self._closed, "faulted": bool(self._fault),
                "lease_active": self._leased,
                "native_worker_running": (
                    self._pending_work is not None and not self._pending_work.done()
                ),
                "owned_model_count": len(self._owned_models),
                "owns_manager": self._manager_owned,
                "owns_service": self._service_owned,
                "owns_llama": self._llama_owned,
                "models": deepcopy(list(self._cleanup_models.values())),
                "services": deepcopy(self._cleanup_services),
                "llama": deepcopy(self._cleanup_llama), "manager": manager,
                "controller_receipt_cleared": (
                    self.llama._owned_process is None
                    if self.llama is not None and hasattr(self.llama, "_owned_process") else None
                ),
                "voice": {
                    "capture_thread_alive": capture is not None and capture.is_alive(),
                    "playback_thread_alive": playback is not None and playback.is_alive(),
                },
            }

    async def aclose(self):
        """Bounded cleanup; a live abandoned worker retains all native resources."""
        async with self._lock:
            if self._closed:
                return
            if self._pending_work is not None and not self._pending_work.done():
                self._quarantine("Native worker is still running; shutdown retained live resources")
                raise LocalRuntimeError(self._fault)
            if self._acquisition_uncertain:
                raise LocalRuntimeError("Partial manager acquisition needs setup-owner verification")
            self._cleaning = True
            try:
                await self.voice_adapter.close()
                await self._stop_chat()
                await self._worker(self._unload_owned)
                await self._worker(self._close_owned_manager)
                self._provider.model = None
                self._attached = False
                self._closed = True
                self._fault = ""
                self._reason = "Native runtime is closed"
                self._release_manager()
                _RETAINED_RUNTIMES.discard(self)
            finally:
                self._cleaning = False

    def _close_owned_manager(self):
        if self._manager_owned:
            self._closed_manager_ref = self.manager
            self.manager.close()
            self._check_abort()
            self._manager_close_completed_ns = time.monotonic_ns()
            if self._sdk.FoundryLocalManager.instance is self.manager:
                raise LocalRuntimeError("Owned native manager close is unverified")
            self._provider.model = None
            self._provider.offline_confirmed = False
            self._models.clear()
            self._catalogs.clear()
            self._release_manager()
            self.manager = None
            self._manager_owned = False
            self._attached = False


def create_native_runtime(config=None, **kwargs) -> NativeRuntime:
    """No SDK import/initialization or native calls until approved ``startup``."""
    return NativeRuntime(config, **kwargs)
