"""Runtime-specific tool wiring; the local path never falls back to cloud tools."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import partial
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlsplit

from .bounds import (
    MAX_INPUT_BYTES,
    MAX_TOOL_RESULT_BYTES,
    RUNTIME_TURN_KEY,
    RuntimeLimitError,
    bounded_json,
    bounded_tool_result,
    failed_tool_value,
    log_model_failure,
    tool_failure_envelope,
)
from .clients import ConfigurationError, required

_OPERATIONAL_TOOLS = {
    "work-orders": ("get_asset", "get_work_orders", "get_vibration_trend"),
    "parts": ("find_part", "check_stock", "order_parts"),
    "scheduling": ("get_crew_schedule", "schedule_crew"),
}
_READ_ONLY_CLOUD_TOOLS = {
    "get_asset", "get_work_orders", "get_vibration_trend", "find_part", "check_stock",
    "knowledge_base_retrieve", "deep_diagnosis",
}
# Pin provenance and the approved section, not model-supplied citations or diagnosis answers.
_DIAGNOSIS_SECTION_SHA256 = "a94af6d9d38737052e9ce42c5db9c8d2d8007c324dddcbf03350e7558d08ca45"
_DIAGNOSIS_SECTION = re.compile(
    r"^## 9\.2 [^\r\n]+\r?\n.*?(?=^#{1,2} |\Z)", re.MULTILINE | re.DOTALL,
)
_MANUAL_TITLE = re.compile(r"^# ([^\r\n]+)\r?$", re.MULTILINE)
_MANUAL_SECTION = re.compile(r"^## (\d+(?:\.\d+)*) ([^\r\n]+)\r?$", re.MULTILINE)
LOGGER = logging.getLogger(__name__)
_RECEIPTS_KEY = "_field_native_retrieval_v1"


def _unique_pairs(pairs):
    value = {}
    for key, child in pairs:
        if key in value:
            raise ValueError("Ambiguous retrieval JSON.")
        value[key] = child
    return value


def _section_order(section: str) -> tuple:
    return tuple(int(part) for part in section.split(".")), section


def _verified_sources(evidence: str, passages: Mapping) -> str:
    entries = []
    for identity in sorted(evidence_passage_ids(evidence)):
        receipt = passages.get(identity)
        if not isinstance(receipt, Mapping):
            continue
        manual, sections = receipt.get("manual"), receipt.get("sections")
        if not isinstance(manual, str) or not manual.strip() or not isinstance(sections, list):
            continue
        pairs = {
            (item["section"], item["heading"]) for item in sections
            if isinstance(item, Mapping)
            and isinstance(item.get("section"), str)
            and re.fullmatch(r"\d+(?:\.\d+)*", item["section"])
            and isinstance(item.get("heading"), str) and item["heading"].strip()
        }
        if pairs:
            headings = ", ".join(
                f"§{section} {heading}"
                for section, heading in sorted(pairs, key=lambda pair: (_section_order(pair[0]), pair[1]))
            )
            entries.append(f"ref {identity} = {manual} {headings}")
    return "Sources (verified): " + "; ".join(entries) if entries else ""


def _configured_diagnosis_context(response, passages: Mapping):
    """Augment before execution and egress, never only in function middleware."""
    replacement = None
    for index, message in enumerate(response.messages):
        for offset, content in enumerate(message.contents):
            if content.type != "function_call" or content.name not in {
                "deep_diagnosis", "work-orders___deep_diagnosis",
            }:
                continue
            arguments = content.arguments
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments, object_pairs_hook=_unique_pairs)
                except (ValueError, TypeError, RecursionError):
                    continue
            if not isinstance(arguments, Mapping) or not isinstance(arguments.get("evidence"), str):
                continue
            evidence = arguments["evidence"]
            sources = _verified_sources(evidence, passages)
            if not evidence.strip() or not sources or evidence.endswith("\n\n" + sources):
                continue
            if replacement is None:
                replacement = deepcopy(response)
            arguments = dict(arguments)
            arguments["evidence"] = evidence + "\n\n" + sources
            target = replacement.messages[index].contents[offset]
            target.arguments = bounded_json(arguments, MAX_INPUT_BYTES)
    return response if replacement is None else replacement


def _model_current_date_result(value: dict, name: str | None) -> None:
    """Omit view-opening metadata only in the exercised model-facing reads."""
    if name not in {
        "get_work_orders", "work-orders___get_work_orders", "check_stock", "parts___check_stock",
    }:
        return
    value.pop("as_of", None)
    structured = value.get("structuredContent")
    if isinstance(structured, dict):
        structured.pop("as_of", None)
    content = value.get("content")
    if not isinstance(content, list):
        return
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        try:
            record = json.loads(item["text"], object_pairs_hook=_unique_pairs)
        except (ValueError, KeyError, TypeError, RecursionError):
            continue
        if isinstance(record, dict) and "as_of" in record:
            record.pop("as_of")
            item["text"] = bounded_json(record, MAX_TOOL_RESULT_BYTES)


def native_manual_receipts(result) -> dict:
    """Parse linked native records; parsing alone never grants runtime authority."""
    if isinstance(result, list) and len(result) == 1 and getattr(result[0], "type", None) == "text":
        result = result[0].text
    try:
        value = json.loads(result, object_pairs_hook=_unique_pairs)
        if (
            not isinstance(value, dict) or value.get("isError") is not False
            or value.get("resultType") != "complete" or value.get("error")
            or not isinstance(value.get("content"), list)
        ):
            return {}
        references, passages = {}, {}
        for item in value["content"]:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            # Native knowledge emits JSON passage arrays and separate JSON reference records.
            record = json.loads(item["text"], object_pairs_hook=_unique_pairs)
            if isinstance(record, dict) and record.get("kind") == "reference":
                identity = str(record["ref_id"])
                if identity in references:
                    return {}
                references[identity] = record
            elif isinstance(record, list):
                for passage in record:
                    if not isinstance(passage, dict):
                        return {}
                    identity = str(passage["ref_id"])
                    if identity in passages:
                        return {}
                    passages[identity] = passage["content"]
        receipts, linked = {}, {}
        for identity, reference in references.items():
            uri = reference.get("uri")
            if (
                not isinstance(uri, str)
                or not re.fullmatch(
                    r"https://[a-z0-9]{3,24}\.blob\.core\.windows\.net/manuals/P-300\.md", uri,
                )
                or reference.get("mimeType") != "application/json"
                or not isinstance(reference.get("sourceData"), dict)
                or reference["sourceData"].get("blob_url") != uri
                or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", identity) is None
            ):
                continue
            passage = passages.get(identity)
            if not isinstance(passage, str):
                continue
            approved = any(
                sha256(" ".join(section.group().split()).encode("utf-8")).hexdigest()
                == _DIAGNOSIS_SECTION_SHA256
                for section in _DIAGNOSIS_SECTION.finditer(passage)
            )
            receipts[identity] = {
                "sha256": sha256(passage.encode("utf-8")).hexdigest(), "diagnosis": approved,
            }
            linked[identity] = (uri, passage, reference["sourceData"].get("snippet"))
        titles, headings, inconsistent = {}, {}, set()
        for uri, passage, snippet in linked.values():
            titles.setdefault(uri, set()).update(
                title for title in _MANUAL_TITLE.findall(passage) if title.strip()
            )
            if snippet is not None and snippet != passage:
                inconsistent.add(uri)
            for section, heading in _MANUAL_SECTION.findall(passage):
                headings.setdefault((uri, section), set()).add(heading)
        for identity, (uri, passage, _) in linked.items():
            names = titles[uri]
            receipts[identity].update({
                "manual": next(iter(names)) if len(names) == 1 and uri not in inconsistent else None,
                "sections": [
                    {"section": section, "heading": heading}
                    for section, heading in sorted(
                        set(_MANUAL_SECTION.findall(passage)),
                        key=lambda pair: (_section_order(pair[0]), pair[1]),
                    )
                    if heading.strip() and len(headings[(uri, section)]) == 1
                ],
            })
        return receipts if any(item["diagnosis"] for item in receipts.values()) else {}
    except (ValueError, TypeError, KeyError, RecursionError, UnicodeError):
        return {}


def _retrieved_diagnosis_manual(result) -> bool:
    return bool(native_manual_receipts(result))


def evidence_passage_ids(evidence: str) -> set[str]:
    """Explicit native references in ordinary evidence, not a new service protocol."""
    return set(re.findall(r"\[ref_id:([a-zA-Z0-9_-]{1,64})\]", evidence))


def _compact_knowledge_result(result):
    """Drop only duplicate snippets from a successfully vetted model-facing result."""
    text = result if isinstance(result, str) else result[0].text
    value = json.loads(text, object_pairs_hook=_unique_pairs)
    records = [
        (item, json.loads(item["text"], object_pairs_hook=_unique_pairs))
        for item in value["content"] if isinstance(item, dict) and item.get("type") == "text"
    ]
    passages = {
        str(passage["ref_id"]): passage["content"]
        for _, record in records if isinstance(record, list) for passage in record
    }
    for item, record in records:
        if not isinstance(record, dict) or record.get("kind") != "reference":
            continue
        source = record.get("sourceData")
        if (
            isinstance(source, dict) and record.get("mimeType") == "application/json"
            and record.get("uri") == source.get("blob_url")
            and isinstance(source.get("snippet"), str)
            and source["snippet"] == passages.get(str(record.get("ref_id")))
        ):
            source.pop("snippet")
            item["text"] = bounded_json(record, MAX_TOOL_RESULT_BYTES, bound="tool_result_bytes")
    encoded = bounded_json(value, MAX_TOOL_RESULT_BYTES, bound="tool_result_bytes")
    if isinstance(result, str):
        return encoded
    compacted = deepcopy(result)
    compacted[0].text = encoded
    return compacted


def cloud_diagnosis_guards() -> list:
    """Keep receipts in host-persisted AgentSession, budgets only in this run."""
    from agent_framework import AgentMiddleware, AgentSession, FunctionMiddleware, MiddlewareFailure
    from pydantic import BaseModel

    via = os.environ.get("TOOLS_VIA", "toolbox")
    if via not in {"toolbox", "direct"}:
        raise ConfigurationError("TOOLS_VIA must be toolbox or direct.")
    class Turn:
        def __init__(self, receipts, policy):
            self.receipts = receipts
            self.read_only = policy is not None
            self.diagnosis_allowed = policy != "procedure-stock-only"
            self.diagnosis_started = False
            self.failed_calls = set()
            self.failures = 0
            self.stop_tools = False
            self.final_requested = False
            self.started = perf_counter()
            self.model_started = self.started
            self.model_input_bytes = -1

        def fail(self, context, canonical, *, code="tool_failed", diagnosis=False):
            self.failed_calls.add(canonical)
            self.failures += 1
            self.stop_tools = diagnosis or self.failures >= 2
            # Core captures raw MCP bodies separately from the parser. A failed
            # body's host-egress carrier must not bypass the redacted envelope.
            context.metadata.pop("_function_result_carrier", None)
            context.result = tool_failure_envelope(
                code="diagnosis_failed" if diagnosis else code,
                correlation=str(context.metadata.get("call_id", "")),
            )
            LOGGER.warning(
                "Bounded tool failure.",
                extra={"runtime.tool_failures": self.failures, "runtime.tools_disabled": self.stop_tools},
            )

    class DiagnosisTurn(AgentMiddleware):
        async def process(self, context, call_next):
            if context.session is None:
                context.session = AgentSession()
            session = context.session
            receipts = session.state.setdefault(_RECEIPTS_KEY, {
                "session_id": session.session_id, "turn": 0, "passages": {},
            })
            if (
                not isinstance(receipts, dict) or receipts.get("session_id") != session.session_id
                or type(receipts.get("turn")) is not int
                or not isinstance(receipts.get("passages"), dict)
            ):
                raise MiddlewareFailure("Trusted native retrieval session state is unavailable.")
            receipts["turn"] += 1
            options = dict(context.options or {})
            metadata = options.pop("metadata", {}) or {}
            policy = metadata.get("field_policy") if isinstance(metadata, Mapping) else None
            if policy not in {None, "unkeyed-read-only", "procedure-stock-only"}:
                raise MiddlewareFailure("The invocation policy must only narrow tool access.")
            context.options = options
            turn = Turn(receipts, policy)
            # Overwrite any caller-supplied runtime kwargs; never deserialize receipts from messages.
            context.function_invocation_kwargs[RUNTIME_TURN_KEY] = turn
            context.client_kwargs[RUNTIME_TURN_KEY] = turn

            @contextmanager
            def loop_boundary():
                try:
                    yield
                except Exception as error:
                    log_model_failure(
                        error, boundary="hosted_loop", model_input_bytes=(
                            error.observed
                            if isinstance(error, RuntimeLimitError) and error.code == "model_input_bytes"
                            else turn.model_input_bytes
                        ),
                        elapsed_ms=max(0, int((perf_counter() - turn.started) * 1000)),
                    )
                    if isinstance(error, (MiddlewareFailure, RuntimeLimitError)):
                        raise
                    raise MiddlewareFailure("Hosted runtime failed; no successful result confirmed.") \
                        from None

            if context.stream:
                context.stream_consumption_context_manager_factories.append(loop_boundary)
            with loop_boundary():
                await call_next()

    class DiagnosisFunctions(FunctionMiddleware):
        async def process(self, context, call_next):
            # Remove the host-only receipt before the SDK can forward runtime kwargs to MCP.
            turn = context.kwargs.pop(RUNTIME_TURN_KEY, None)
            if not isinstance(turn, Turn):
                raise MiddlewareFailure("The trusted runtime turn is unavailable.")
            if turn.read_only:
                _enforce_read_only_call(context)
            arguments = context.arguments
            if isinstance(arguments, BaseModel):
                arguments = arguments.model_dump(mode="json")
            try:
                canonical = sha256(json.dumps(
                    [context.function.name, arguments], sort_keys=True, ensure_ascii=False,
                    allow_nan=False, separators=(",", ":"),
                ).encode("utf-8")).hexdigest()
            except (TypeError, ValueError, UnicodeError, RecursionError):
                raise MiddlewareFailure("Tool arguments cannot be safely canonicalized.") from None
            if turn.stop_tools:
                raise MiddlewareFailure("No tool execution is permitted after the failure budget.")
            if canonical in turn.failed_calls:
                turn.fail(context, canonical, code="tool_repeat_blocked")
                return
            diagnosis = context.function.name in {"deep_diagnosis", "work-orders___deep_diagnosis"}
            if diagnosis:
                if not turn.diagnosis_allowed:
                    raise MiddlewareFailure("The invocation policy does not permit diagnosis.")
                evidence = arguments.get("evidence") if isinstance(arguments, Mapping) else None
                ids = evidence_passage_ids(evidence) if isinstance(evidence, str) else set()
                passages = turn.receipts["passages"]
                if not isinstance(evidence, str) or not evidence.strip() or (
                    via == "toolbox" and (
                        not ids or not ids <= passages.keys()
                        or not any(passages[identity]["diagnosis"] for identity in ids)
                    )
                ):
                    raise MiddlewareFailure(
                        "Cloud diagnosis requires nonempty evidence referencing verified native "
                        "P-300 passage IDs from this conversation."
                    )
                if turn.diagnosis_started:
                    raise MiddlewareFailure("Only one cloud diagnosis is permitted per turn.")
                turn.diagnosis_started = True
                LOGGER.info(
                    "Conversation retrieval receipt used.",
                    extra={
                        "runtime.retrieval.current_turn": (
                            bool(ids and ids <= passages.keys())
                            and all(
                                passages[identity]["turn"] == turn.receipts["turn"]
                                for identity in ids
                            )
                        ),
                        "runtime.retrieval.passage_count": len(ids),
                    },
                )
            try:
                await call_next()
            except MiddlewareFailure:
                raise
            except Exception:  # noqa: BLE001 - provider exceptions never reach model-visible content.
                turn.fail(context, canonical, diagnosis=diagnosis)
                return
            if failed_tool_value(context.result):
                turn.fail(context, canonical, diagnosis=diagnosis)
                return
            if (
                context.function.name == "knowledge___knowledge_base_retrieve"
                and (new_receipts := native_manual_receipts(context.result))
            ):
                passages = turn.receipts["passages"]
                if len(passages.keys() | new_receipts.keys()) > 64:
                    raise MiddlewareFailure("The bounded conversation retrieval receipt store is full.")
                for identity, receipt in new_receipts.items():
                    passages[identity] = {**receipt, "turn": turn.receipts["turn"]}
                context.result = _compact_knowledge_result(context.result)

    return [DiagnosisTurn(), DiagnosisFunctions()]


def cloud_diagnosis_mode() -> tuple[str, bool]:
    via = os.environ.get("DIAGNOSIS_VIA", "hosted")
    read_only = os.environ.get("FIELD_READ_ONLY", "0")
    if via not in {"hosted", "mcp"} or read_only not in {"0", "1"}:
        raise ConfigurationError(
            "DIAGNOSIS_VIA must be hosted or mcp; FIELD_READ_ONLY must be 0 or 1."
        )
    return via, read_only == "1"


def _cloud_operational_tools(label: str, via: str, read_only: bool) -> tuple[str, ...]:
    names = _OPERATIONAL_TOOLS[label]
    if via == "mcp" and label == "work-orders":
        names += ("deep_diagnosis",)
    return tuple(name for name in names if not read_only or name in _READ_ONLY_CLOUD_TOOLS)


def _enforce_read_only_call(context):
    from agent_framework import MiddlewareFailure
    from pydantic import BaseModel

    name = context.function.name
    if "___" in name:
        label, name = name.split("___", 1)
        expected = (
            ("knowledge_base_retrieve",) if label == "knowledge"
            else _cloud_operational_tools(label, "mcp", True)
            if label in _OPERATIONAL_TOOLS else ()
        )
        if name not in expected:
            raise MiddlewareFailure("The hosted read-only smoke rejects this tool source.")
    arguments = context.arguments
    if isinstance(arguments, BaseModel):
        arguments = arguments.model_dump(mode="json")
    if (
        name not in _READ_ONLY_CLOUD_TOOLS
        or not isinstance(arguments, Mapping)
        or arguments.get("idempotency_key") is not None
        or (name == "deep_diagnosis" and cloud_diagnosis_mode()[0] == "hosted")
    ):
        raise MiddlewareFailure("The hosted read-only smoke does not permit this action.")


def read_only_cloud_guard():
    """Enforce the smoke's read-only policy before any automatic function call."""
    from agent_framework import FunctionMiddleware

    class ReadOnlyCloud(FunctionMiddleware):
        async def process(self, context, call_next):
            _enforce_read_only_call(context)
            await call_next()

    return ReadOnlyCloud()


def _toolbox_url() -> str:
    url = required("TOOLBOX_ENDPOINT")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".services.ai.azure.com")
        or "/toolboxes/" not in parsed.path
        or not parsed.path.endswith("/mcp")
        or parse_qs(parsed.query) != {"api-version": ["v1"]}
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ConfigurationError("TOOLBOX_ENDPOINT must be a Foundry MCP URL with api-version=v1.")
    return url


def _direct_endpoints() -> list[tuple[str, str]]:
    result = []
    for label, variable in (
        ("work-orders", "MCP_WORK_ORDERS_URL"),
        ("parts", "MCP_PARTS_URL"),
        ("scheduling", "MCP_SCHEDULING_URL"),
    ):
        url = required(variable)
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".azurecontainerapps.io")
            or parsed.path != "/mcp"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ConfigurationError(f"{variable} must be an authenticated Container Apps /mcp URL.")
        result.append((label, url))
    if len({url for _, url in result}) != 3:
        raise ConfigurationError("Direct mode requires three distinct MCP server endpoints.")
    return result


def _local_executable(path: Path, *, under_outputs: bool) -> Path:
    from local_runtime.manuals import LocalToolError, local_path

    try:
        candidate = Path(path)
        if under_outputs:
            candidate = local_path(candidate)
        elif not candidate.is_absolute() or any(
            part.is_symlink() or part.is_junction() for part in (candidate, *candidate.parents)
        ):
            raise ValueError
        if not candidate.is_file():
            raise ValueError
        return candidate
    except (OSError, ValueError, LocalToolError):
        raise ConfigurationError("A trusted, existing local executable is required.") from None


def _mxc_policy(label: str, command: list[str], data: Path, outbox: Path) -> tuple[str, list[str]]:
    from local_runtime.manuals import PROJECT_ROOT, LocalToolError, local_path
    from local_runtime.model_manager import LocalRuntimeError, trusted_file, verify_arm64_pe

    executable = _local_executable(Path(required("MXC_EXECUTABLE")), under_outputs=True)
    if executable.name.casefold() != "wxc-exec.exe":
        raise ConfigurationError("MXC_EXECUTABLE must name the approved wxc-exec.exe.")
    try:
        trusted_file(executable, required("MXC_EXECUTABLE_SHA256"))
        verify_arm64_pe(executable)
        policies = local_path(
            Path(os.environ.get("MXC_POLICY_DIR", PROJECT_ROOT / "mxc")), directory=True
        )
        path = local_path(policies / f"{label}.json")
        if not path.is_file() or path.stat().st_size > 65536:
            raise ValueError
        policy = json.loads(path.read_text(encoding="utf-8"))
        if set(policy) - {
            "version", "containerId", "containment", "process",
            "filesystem", "network", "ui", "processContainer", "fallback", "telemetry",
        }:
            raise ValueError
        if (
            policy["version"] != "1.0.0"
            or policy["containerId"] != f"cfa-{label}"
            or policy["containment"] != "processcontainer"
            or policy["process"] != {
                "commandLine": subprocess.list2cmdline(command),
                "cwd": str(outbox),
                "timeout": 0,
            }
            or policy["network"] != {
                "egress": {"default": "deny"},
                "ingress": {"default": "deny", "hostLoopback": "deny"},
            }
            or policy["ui"] != {"disable": True}
            or policy.get("fallback", {"allowDaclMutation": False}) != {"allowDaclMutation": False}
            or policy.get("telemetry", {"enabled": False}) != {"enabled": False}
            or set(policy["filesystem"]) != {"readonlyPaths", "readwritePaths"}
            or policy["filesystem"]["readwritePaths"] != [str(outbox)]
            or set(map(Path, policy["filesystem"]["readonlyPaths"])) != {
                Path(sys.prefix), Path(sys.base_prefix), PROJECT_ROOT, data
            }
        ):
            raise ValueError
        for directory in policy["filesystem"]["readonlyPaths"]:
            candidate = Path(directory)
            if not candidate.is_absolute() or any(
                part.is_symlink() or part.is_junction()
                for part in (candidate, *candidate.parents)
            ):
                raise ValueError
        if "processContainer" in policy:
            containment = policy["processContainer"]
            if set(containment) != {"captureDenials"}:
                raise ValueError
            capture = containment["captureDenials"]
            if set(capture) != {"mode", "outputPath"} or capture["mode"] != "block":
                raise ValueError
            local_path(Path(capture["outputPath"])).relative_to(outbox)
    except (KeyError, TypeError, ValueError, OSError, LocalToolError, LocalRuntimeError):
        raise ConfigurationError(
            "The local MXC policy must match the isolated queue command and deny network/UI."
        ) from None
    return str(executable), [str(path)]


def local_launch_configuration() -> list[dict]:
    """Validate fixed local subprocesses without starting them or creating snapshots."""
    from local_runtime.manuals import (
        PROJECT_ROOT,
        LocalToolError,
        local_data_directory,
        local_path,
        manuals_database,
    )
    from local_runtime.review_queue import local_outbox_directory

    use_mxc = os.environ.get("USE_MXC", "1")
    if use_mxc not in {"0", "1"}:
        raise ConfigurationError("USE_MXC must be 0 or 1.")
    try:
        data = local_data_directory()
        outbox = local_outbox_directory()
        if not local_path(data / "field.db").is_file() or not manuals_database().is_file():
            raise ConfigurationError("Approved field.db and manuals.db snapshots are required.")
        local_path(outbox / "outbox.db")
        if data == outbox or data.is_relative_to(outbox):
            raise ConfigurationError("The mutable outbox must be separate from the snapshot.")
        python = _local_executable(Path(sys.executable), under_outputs=False)
        configurations = []
        for label in _OPERATIONAL_TOOLS:
            script = local_path(
                PROJECT_ROOT / "src" / "mcp_servers" / label.replace("-", "_") / "server.py"
            )
            if not script.is_file():
                raise ConfigurationError("The local MCP server script is unavailable.")
            command = [
                str(python), "-I", "-B", str(script), "--stdio",
                "--backend", "sqlite", "--write-mode", "queue",
                "--data", str(data), "--outbox", str(outbox),
            ]
            executable, args = (
                _mxc_policy(label, command, data, outbox)
                if use_mxc == "1"
                else (command[0], command[1:])
            )
            configurations.append({
                "name": label,
                "command": executable,
                "args": args,
                "cwd": str(PROJECT_ROOT),
                "env": {
                    "DATA_BACKEND": "sqlite", "WRITE_MODE": "queue", "SCHEDULER": "ortools",
                    "MCP_DIAGNOSIS_ENABLED": "0",
                },
            })
        return configurations
    except LocalToolError as error:
        raise ConfigurationError(str(error)) from None


def local_tools() -> list:
    """Build three isolated queued stdio servers and two bounded offline function tools."""
    configurations = local_launch_configuration()
    try:
        from agent_framework import MCPStdioTool, tool
    except ImportError:
        raise ConfigurationError("The pinned local Agent Framework/MCP dependencies are required.") from None
    from local_runtime.manuals import search_manuals
    from local_runtime.review_queue import queue_for_cloud_review

    tools = [
        MCPStdioTool(
            **config,
            load_prompts=False,
            request_timeout=20,
            allowed_tools=_OPERATIONAL_TOOLS[config["name"]],
            parse_tool_results=partial(bounded_tool_result, local_diagnostics=True),
            max_host_payload_size_bytes=MAX_TOOL_RESULT_BYTES,
        )
        for config in configurations
    ]
    return [
        *tools,
        tool(search_manuals, result_parser=lambda value: bounded_json(value, MAX_TOOL_RESULT_BYTES)),
        tool(
            queue_for_cloud_review,
            result_parser=lambda value: bounded_json(value, MAX_TOOL_RESULT_BYTES),
        ),
    ]


def _cloud_configuration() -> tuple[str, str | None, list[tuple[str, str]], str | None]:
    cloud_diagnosis_mode()
    via = os.environ.get("TOOLS_VIA", "toolbox")
    if via not in {"toolbox", "direct"}:
        raise ConfigurationError("TOOLS_VIA must be toolbox or direct.")
    endpoint = _toolbox_url() if via == "toolbox" else None
    endpoints = _direct_endpoints() if via == "direct" else []
    key = required("MCP_API_KEY") if via == "direct" else None
    return via, endpoint, endpoints, key


def validate_cloud_configuration() -> None:
    _cloud_configuration()


def cloud_tools(credential) -> list:
    via, endpoint, endpoints, key = _cloud_configuration()
    diagnosis_via, read_only = cloud_diagnosis_mode()
    try:
        from agent_framework import MCPStreamableHTTPTool, tool
        from agent_framework._mcp import _MCPConnection
        from agent_framework.foundry import FoundryToolbox
        from mcp import types
    except ImportError:
        raise ConfigurationError("The pinned Phase 7 agent/hosting dependencies are required.") from None

    class SingleAttempt:
        # Core 1.23.0 otherwise reconnects and resends a failed tools/call once.
        # Treat connection loss as final for this invocation, including uncertain writes.
        def _is_connection_loss(self, exception):
            return False

        async def connect(self, *, reset=False):
            await super().connect(reset=reset)
            lifecycle = getattr(credential, "field_lifecycle", None)
            if lifecycle is not None:
                lifecycle.mark("mcp_session_initialized")

    if via == "toolbox":
        field_discovery: ContextVar[bool] = ContextVar("field_tool_discovery", default=False)
        needs_optional_compat = version("agent-framework-core") == "1.23.0"

        class FieldToolListing:
            def __init__(self, connection: _MCPConnection) -> None:
                self.connection = connection
                self.client = connection.client
                self.session = connection.session
                self.is_framework_owned = connection.is_framework_owned
                self.call_tool = connection.call_tool
                self.get_prompt = connection.get_prompt
                self.list_prompts_page = connection.list_prompts_page
                self.set_logging_level = connection.set_logging_level
                self.check_connection = connection.check_connection
                self.read_resource = connection.read_resource

            async def list_tools_page(
                self, params: types.PaginatedRequestParams | None,
            ) -> types.ListToolsResult:
                listing = await self.connection.list_tools_page(params)
                tools = []
                for descriptor in listing.tools:
                    if (
                        needs_optional_compat and descriptor.execution is not None
                        and descriptor.execution.task_support == "optional"
                    ):
                        descriptor = descriptor.model_copy(update={
                            "execution": descriptor.execution.model_copy(
                                update={"task_support": None},
                            ),
                        })
                    if descriptor.name == "parts___check_stock":
                        schema = deepcopy(descriptor.input_schema)
                        schema.get("properties", {}).pop("locations", None)
                        schema["required"] = [
                            name for name in schema.get("required", []) if name != "locations"
                        ]
                        descriptor = descriptor.model_copy(update={
                            "input_schema": schema,
                            "description": (descriptor.description or "") + (
                                " This agent retrieves the complete authorized stock view. "
                                "Supply only part_number; location filters are not accepted."
                            ),
                        })
                    tools.append(descriptor)
                return listing.model_copy(update={"tools": tools})

        class FieldToolbox(SingleAttempt, FoundryToolbox):
            """Use ordinary optional-task calls and the field agent's full stock view."""

            async def _load_tools_locked(self) -> None:
                token = field_discovery.set(True)
                try:
                    await super()._load_tools_locked()
                finally:
                    field_discovery.reset(token)

            def _require_connection(self) -> _MCPConnection:
                connection = super()._require_connection()
                if field_discovery.get():
                    return FieldToolListing(connection)
                return connection

        tools = [
            FieldToolbox(
                credential,
                url=endpoint,
                timeout=100.0 if diagnosis_via == "mcp" else 20.0,
                request_timeout=100 if diagnosis_via == "mcp" else 20,
                allowed_tools=[
                    *(f"{label}___{name}" for label in _OPERATIONAL_TOOLS
                      for name in _cloud_operational_tools(label, diagnosis_via, read_only)),
                    "knowledge___knowledge_base_retrieve",
                ],
                parse_tool_results=bounded_tool_result,
            )
        ]
    else:
        class FieldDirect(SingleAttempt, MCPStreamableHTTPTool):
            pass

        tools = [
            FieldDirect(
                name=label,
                url=url,
                static_headers={"x-api-key": key},
                load_prompts=False,
                request_timeout=100 if diagnosis_via == "mcp" and label == "work-orders" else 20,
                allowed_tools=_cloud_operational_tools(label, diagnosis_via, read_only),
                parse_tool_results=bounded_tool_result,
            )
            for label, url in endpoints
        ]
    if diagnosis_via == "mcp" or read_only:
        return tools
    from .diagnosis import deep_diagnosis

    return [*tools, tool(deep_diagnosis, approval_mode="never_require")]
