"""Lazy, renewable Entra client for explicit Field Console CLOUD turns only."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack
from copy import deepcopy
from uuid import uuid4

from field_agent.bounds import (
    CLOUD_INVOCATION_LIMITS,
    MAX_INPUT_BYTES,
    MAX_MODEL_TOKENS,
    MAX_OUTPUT_BYTES,
    MAX_TOOL_RESULT_BYTES,
    RuntimeLimitError,
    bounded_json,
    failed_tool_value,
)
from field_agent.clients import _project_endpoint
from field_agent.envelope import citation_envelope

AGENT_NAME = "contoso-field-agent"
TIMEOUT = CLOUD_INVOCATION_LIMITS["max_duration_seconds"]
FAILURE = (
    "CLOUD request failed. Verify Entra sign-in, hosted endpoint and permissions. "
    "No local fallback or automatic retry was attempted."
)
LOGGER = logging.getLogger(__name__)


class ConsoleCloudError(RuntimeError):
    """Fixed, payload-free public error."""


def _index(value):
    if type(value) is not int or not 0 <= value < 100:
        raise ConsoleCloudError("CLOUD returned an unsupported stream index.")
    return value


def _preserves(previous, current, key=None):
    if isinstance(previous, dict):
        return isinstance(current, dict) and all(
            name in current and _preserves(value, current[name], name)
            for name, value in previous.items() if name != "status"
        )
    if isinstance(previous, list):
        return isinstance(current, list) and len(current) >= len(previous) and all(
            _preserves(value, current[index]) for index, value in enumerate(previous)
        )
    if isinstance(previous, str) and key not in {"id", "call_id", "name", "type", "role"}:
        return isinstance(current, str) and current.startswith(previous)
    return current == previous


class _Output:
    """Count current logical items, never repeated response/SSE envelopes."""

    def __init__(self):
        self.items = {}
        self._agent_references = {}

    def _set(self, index, path, value, *, append=False):
        index = _index(index)
        item = self.items.setdefault(index, {})
        target = item
        for offset, key in enumerate(path[:-1]):
            following = path[offset + 1]
            if isinstance(target, list):
                key = _index(key)
                while len(target) <= key:
                    target.append({})
                target = target[key]
            else:
                target = target.setdefault(key, [] if isinstance(following, int) else {})
        previous = target.get(path[-1], "")
        if not isinstance(value, str) or (not append and not value.startswith(previous)):
            raise ConsoleCloudError("CLOUD stream content could not be reconciled.")
        value = previous + value if append else value
        target[path[-1]] = value

    def snapshot(self, index, item):
        index = _index(index)
        if not isinstance(item, dict):
            raise ConsoleCloudError("CLOUD returned an unsupported output item.")
        if "agent_reference" in item:
            if index in self._agent_references and item["agent_reference"] != self._agent_references[index]:
                raise ConsoleCloudError("CLOUD stream content could not be reconciled.")
            self._agent_references[index] = deepcopy(item["agent_reference"])
        # Foundry can omit this envelope annotation from the final output item.
        previous = {key: value for key, value in self.items.get(index, {}).items()
                    if key != "agent_reference"}
        if not _preserves(previous, item):
            raise ConsoleCloudError("CLOUD stream content could not be reconciled.")
        self.items[index] = deepcopy(item)

    def apply(self, event):
        bounded_json(event, MAX_OUTPUT_BYTES, bound="model_stream_update_bytes")
        kind = event["type"]
        if kind in {"response.output_item.added", "response.output_item.done"}:
            self.snapshot(event["output_index"], event["item"])
        elif kind.endswith((".delta", ".done")) and kind not in {
            "response.content_part.done", "response.reasoning_summary_part.done",
        }:
            base = kind.rsplit(".", 1)[0]
            paths = {
                "response.output_text": ("content", event.get("content_index"), "text"),
                "response.refusal": ("content", event.get("content_index"), "refusal"),
                "response.reasoning_text": ("content", event.get("content_index"), "text"),
                "response.reasoning_summary_text": (
                    "summary", event.get("summary_index"), "text",
                ),
                "response.function_call_arguments": ("arguments",),
                "response.mcp_call_arguments": ("arguments",),
            }
            if base not in paths:
                raise ConsoleCloudError("CLOUD returned unsupported streamed content.")
            path = paths[base]
            if len(path) == 3:
                _index(path[1])
            index = _index(event["output_index"])
            item = self.items.setdefault(index, {})
            if item.get("id", event["item_id"]) != event["item_id"]:
                raise ConsoleCloudError("CLOUD stream identity changed.")
            item.setdefault("id", event["item_id"])
            if base in {"response.output_text", "response.refusal"}:
                item.setdefault("type", "message")
                item.setdefault("role", "assistant")
            elif "reasoning" in base:
                item.setdefault("type", "reasoning")
            self._set(
                index, path,
                event["delta"] if kind.endswith(".delta") else event[path[-1]],
                append=kind.endswith(".delta"),
            )
            if len(path) == 3:
                item[path[0]][path[1]].setdefault(
                    "type", "summary_text" if base == "response.reasoning_summary_text"
                    else base.removeprefix("response."),
                )
        elif kind in {
            "response.content_part.added", "response.content_part.done",
            "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
        }:
            index = _index(event["output_index"])
            item = deepcopy(self.items.get(index, {"id": event["item_id"]}))
            field, position = (
                ("content", event.get("content_index")) if "content_part" in kind
                else ("summary", event.get("summary_index"))
            )
            parts = item.setdefault(field, [])
            position = _index(position)
            while len(parts) <= position:
                parts.append({})
            parts[position] = event["part"]
            self.snapshot(index, item)
        bounded_json(
            [self.items[key] for key in sorted(self.items)], MAX_OUTPUT_BYTES,
            bound="model_stream_total_bytes",
        )

    def finish(self, response):
        output = response.get("output")
        if not isinstance(output, list) or len(output) > 100:
            raise ConsoleCloudError("CLOUD returned an unsupported response.")
        if set(self.items) - set(range(len(output))):
            raise ConsoleCloudError("CLOUD final output omitted streamed content.")
        for index, item in enumerate(output):
            self.snapshot(index, item)
        bounded_json(output, MAX_OUTPUT_BYTES, bound="model_output_bytes")
        return output

    def text(self):
        return "".join(
            part.get("text", part.get("refusal", ""))
            for index in sorted(self.items)
            for part in self.items[index].get("content", [])
            if self.items[index].get("type") == "message"
            and self.items[index].get("role") == "assistant" and isinstance(part, dict)
            and part.get("type") in {"output_text", "refusal"}
        )


def _usage(value):
    return {
        key: value[key] for key in ("input_tokens", "output_tokens", "total_tokens")
        if isinstance(value, dict) and type(value.get(key)) is int and value[key] >= 0
    }


class ConsoleCloud:
    """One console-owned SDK/credential lifetime; each stream owns its teardown."""

    def __init__(self, *, correlate_requests=False, retain_history=True, diagnostic_observer=None):
        self.endpoint = _project_endpoint()
        self._correlate_requests = correlate_requests
        self._retain_history = retain_history
        self._diagnostic_observer = diagnostic_observer
        self._stack = None
        self._client = None
        self._history = []
        self._uncertain = False
        self._credential = None
        self._prepared_token = None
        self._project = None
        self._definition_info = {"model": None, "source": "not_reported",
                                 "reason": "Agent definition was not read.", "agent_version": None}

    async def prepare(self):
        from azure.core.exceptions import AzureError

        try:
            await self._open()
            self._prepared_token = await self._credential.get_token("https://ai.azure.com/.default")
            if self._correlate_requests:
                await self._read_model_definition()
        except (AzureError, OSError, RuntimeError, TypeError, ValueError):
            raise ConsoleCloudError("Cloud preparation failed; no sign-in or authentication fallback was attempted.") from None

    async def _read_model_definition(self):
        from azure.core.exceptions import AzureError

        from .model_metadata import definition_model

        try:
            value = (await self._project.agents.get(AGENT_NAME)).as_dict()
            self._definition_info = definition_model(value, AGENT_NAME)
        except (AzureError, AttributeError, OSError, TypeError, ValueError) as error:
            status = getattr(error, "status_code", None)
            self._definition_info = {"model": None, "source": "not_reported", "agent_version": None,
                "reason": f"Agent definition read unavailable ({type(error).__name__}, HTTP {status})."}
            LOGGER.warning("Cloud model definition read unavailable (%s, HTTP %s).", type(error).__name__, status)

    async def _open(self):
        if self._client is not None:
            return
        try:
            import httpx2
            from azure.ai.projects.aio import AIProjectClient
            from azure.core.pipeline.transport import AsyncioRequestsTransport
            from azure.identity.aio import AzureCliCredential
            from openai import DefaultAsyncHttpxClient
        except ImportError:
            raise ConsoleCloudError("CLOUD requires the pinned Azure/OpenAI dependencies.") from None
        async with AsyncExitStack() as stack:
            credential = await stack.enter_async_context(AzureCliCredential(process_timeout=15))
            project = await stack.enter_async_context(AIProjectClient(
                endpoint=self.endpoint, credential=credential, allow_preview=True,
                transport=AsyncioRequestsTransport(use_env_settings=False),
                retry_total=0, connection_timeout=15, read_timeout=TIMEOUT,
                logging_enable=False,
            ))
            transport = await stack.enter_async_context(DefaultAsyncHttpxClient(
                transport=httpx2.AsyncHTTPTransport(retries=0, trust_env=False),
                trust_env=False, follow_redirects=False,
            ))
            # get_openai_client retains the SDK's renewable async token provider.
            client = await stack.enter_async_context(project.get_openai_client(
                agent_name=AGENT_NAME, http_client=transport, max_retries=0, timeout=TIMEOUT,
            ))
            self._stack, self._client = stack.pop_all(), client
            self._credential = credential
            self._project = project

    async def close(self):
        if self._stack is not None:
            try:
                await self._stack.aclose()
            except Exception:  # noqa: BLE001 - shutdown diagnostics are not public provider output.
                raise ConsoleCloudError("CLOUD client cleanup failed; shutdown is unverified.") from None
            finally:
                self._stack = self._client = None
                self._credential = self._prepared_token = None
                self._project = None

    async def stream(self, prompt):
        if self._uncertain:
            raise ConsoleCloudError(
                "The previous CLOUD turn did not complete. Verify hosted effects before "
                "starting a new console session; no retry or fallback was attempted."
            )
        if _project_endpoint() != self.endpoint:
            raise ConsoleCloudError("CLOUD configuration changed; restart the console explicitly.")
        history = self._history + [{"role": "user", "content": prompt}]
        bounded_json(history, MAX_INPUT_BYTES, bound="model_input_bytes")
        output, calls, citations = _Output(), {}, {}
        complete = False
        trace_id = uuid4().hex if self._correlate_requests else None
        headers = {"traceparent": f"00-{trace_id}-{uuid4().hex[:16]}-01"} if trace_id else {}
        stream_models = set()
        native_kind = None
        try:
            async with asyncio.timeout(TIMEOUT):
                await self._open()
                yield {"type": "started", "runtime": "CLOUD"}
                async with await self._client.responses.create(
                    input=history, stream=True, store=False,
                    max_output_tokens=MAX_MODEL_TOKENS, parallel_tool_calls=False,
                    timeout=TIMEOUT,
                    **({"extra_headers": headers} if headers else {}),
                ) as stream:
                    async for native in stream:
                        event = native.model_dump(mode="json", exclude_none=True)
                        reported = event.get("response", {}).get("model")
                        if isinstance(reported, str) and reported.strip():
                            stream_models.add(reported)
                        kind = event["type"]
                        native_kind = kind
                        if kind in {"error", "response.failed", "response.incomplete"}:
                            raise ConsoleCloudError(FAILURE)
                        if complete:
                            raise ConsoleCloudError("CLOUD returned data after its completed response.")
                        output.apply(event)
                        if kind in {"response.output_item.added", "response.output_item.done"}:
                            async for update in self._tool(
                                event["item"], calls, citations,
                                done=kind == "response.output_item.done",
                            ):
                                yield update
                        if kind in {"response.output_text.delta", "response.refusal.delta"}:
                            text = output.text()
                            if len(text) > 24_000:
                                raise ConsoleCloudError("CLOUD answer exceeded the console turn limit.")
                            yield {"type": "delta", "text": text, "runtime": "CLOUD"}
                        if kind != "response.completed":
                            continue
                        response = event["response"]
                        if response.get("status") != "completed" or response.get("error"):
                            raise ConsoleCloudError(FAILURE)
                        items = output.finish(response)
                        for item in items:
                            async for update in self._tool(item, calls, citations, done=True):
                                yield update
                        if any(not call.get("done") for call in calls.values()):
                            raise ConsoleCloudError("CLOUD finished without a tool result.")
                        self._history = history + items if self._retain_history else []
                        text = output.text()
                        if not text:
                            raise ConsoleCloudError("CLOUD response did not contain an answer.")
                        if len(text) > 24_000:
                            raise ConsoleCloudError("CLOUD answer exceeded the console turn limit.")
                        complete = True
                        model = response.get("model")
                        model_source, model_reason = "response.body.model", None
                        if not isinstance(model, str) or not model.strip():
                            if len(stream_models) == 1:
                                model, model_source = next(iter(stream_models)), "stream.response.model"
                            else:
                                references = {str(ref.get("version")) for ref in output._agent_references.values()
                                              if isinstance(ref, dict) and ref.get("name") == AGENT_NAME}
                                info = self._definition_info
                                if (len(stream_models) > 1 or info["agent_version"] is not None
                                        and references and references != {str(info["agent_version"])}):
                                    model, model_source = None, "not_reported"
                                    model_reason = "Response model/version metadata is inconsistent with the prepared definition."
                                else:
                                    model, model_source, model_reason = info["model"], info["source"], info["reason"]
                        section_index = {}
                        for manual, section in citations:
                            section_index.setdefault(manual, set()).add(section)
                        yield {"type": "usage", "runtime": "CLOUD",
                               "tokens": _usage(response.get("usage")), "external_usd": None}
                        yield {
                            "type": "answer", "runtime": "CLOUD", "text": text,
                            "model": model, "model_source": model_source, "model_reason": model_reason,
                            "response_id": response.get("id"),
                            **({"cloud_trace_id": trace_id} if trace_id else {}),
                            "provider": None, "external_usd": None,
                            "citations": list(citations.values()),
                            **citation_envelope(text, section_index),
                        }
                    if complete:
                        yield {"type": "done", "runtime": "CLOUD"}
                        return
                raise ConsoleCloudError("CLOUD stream ended without a completed response.")
        except (ConsoleCloudError, RuntimeLimitError) as error:
            self._record_failure(error, trace_id, native_kind)
            raise
        except Exception as error:  # noqa: BLE001 - SDK diagnostics may contain credentials/provider bodies.
            self._record_failure(error, trace_id, native_kind)
            raise ConsoleCloudError(FAILURE) from None
        finally:
            if not complete:
                self._uncertain = True

    def _record_failure(self, error, trace_id, native_kind):
        if self._diagnostic_observer is None:
            return
        from field_agent.telemetry import safe_failure_details

        value = {"error_type": type(error).__name__, "cloud_trace_id": trace_id,
                 "last_native_event": native_kind, **safe_failure_details(error)}
        if isinstance(error, ConsoleCloudError):
            value["public_message"] = str(error)
        self._diagnostic_observer(value)

    async def _tool(self, item, calls, citations, *, done):
        kind = item.get("type")
        if kind not in {"function_call", "function_call_output", "mcp_call"}:
            return
        identity = item.get("call_id") if kind != "mcp_call" else item.get("id")
        if not isinstance(identity, str) or not identity:
            raise ConsoleCloudError("CLOUD returned an unpaired tool event.")
        if kind != "function_call_output" and identity not in calls:
            if len(calls) >= CLOUD_INVOCATION_LIMITS["max_function_calls"]:
                raise ConsoleCloudError("CLOUD tool timeline exceeded its limit.")
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise ConsoleCloudError("CLOUD returned an unnamed tool event.")
            calls[identity] = {"name": name, "started": time.monotonic(), "done": False,
                               "item_id": item.get("id")}
            yield {"type": "tool", "runtime": "CLOUD", "call_id": identity,
                   "tool": name, "state": "running", "latency_ms": None, "tokens": None,
                   **({"arguments": item["arguments"]} if item.get("arguments") else {})}
        elif kind != "function_call_output" and (
            item.get("name") != calls[identity]["name"]
            or item.get("id") != calls[identity]["item_id"]
        ):
            raise ConsoleCloudError("CLOUD tool identity changed.")
        if kind != "function_call_output" and item.get("arguments"):
            calls[identity]["arguments"] = item["arguments"]
        if kind == "function_call" or not done:
            return
        if identity not in calls:
            raise ConsoleCloudError("CLOUD returned an unpaired tool result.")
        call = calls[identity]
        if call["done"]:
            if item.get("id") != call["result_id"]:
                raise ConsoleCloudError("CLOUD returned an ambiguous repeated tool result.")
            return
        result = item.get("output")
        bounded_json(result, MAX_TOOL_RESULT_BYTES, bound="tool_result_bytes")
        failed = bool(item.get("error")) or item.get("status") in {"failed", "incomplete"}
        failed |= failed_tool_value(result)
        call["done"] = True
        call["result_id"] = item.get("id")
        yield {
            "type": "tool", "runtime": "CLOUD", "call_id": identity,
            "tool": call["name"], "state": "failed" if failed else "complete",
            "latency_ms": round((time.monotonic() - call["started"]) * 1000, 1),
            "latency_source": "console_observed", "tokens": None,
            "result": "Tool failed." if failed else result,
            **({"arguments": call["arguments"]} if "arguments" in call else {}),
        }
        if call["name"].split("___")[-1] == "knowledge_base_retrieve" and not failed:
            from field_agent.tools_registry import native_manual_receipts

            for receipt in native_manual_receipts(result).values():
                if receipt.get("manual"):
                    for section in receipt["sections"]:
                        key = receipt["manual"], section["section"]
                        citations[key] = {"manual": key[0], "section": key[1],
                                          "title": section["heading"], "text": ""}
            yield {"type": "citations", "items": list(citations.values())}
