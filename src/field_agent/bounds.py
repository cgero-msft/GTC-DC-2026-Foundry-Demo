"""Request bounds independent of optional SDK imports.

SDK iteration limits include one final tool-less model call. Its function-count
and duration limits are best-effort, checked after a whole tool batch, not hard
pre-execution limits. Each model call is independently token- and input-bounded.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from copy import deepcopy
from io import StringIO
from time import perf_counter
from typing import Literal, get_args

MAX_MODEL_TOKENS = 2048
MAX_INPUT_BYTES = 65536
MAX_OUTPUT_BYTES = 32768
MAX_TOOL_RESULT_BYTES = 16384
MAX_TOOL_FAILURE_BYTES = 512
RUNTIME_TURN_KEY = "_field_runtime_turn"
CLOUD_INVOCATION_LIMITS = {
    "max_iterations": 8,
    "max_function_calls": 12,
    "max_duration_seconds": 120.0,
    "allow_concurrent_invocation": False,
    "include_detailed_errors": False,
}
LOGGER = logging.getLogger(__name__)
Bound = Literal[
    "runtime_data_bytes", "model_input_bytes", "model_output_bytes",
    "model_stream_update_bytes", "model_stream_total_bytes", "tool_result_bytes",
    "streamed_arguments_bytes", "pending_function_calls",
]
_MODEL_ERROR_TYPES = frozenset({
    "ChatClientException", "ChatClientInvalidRequestException", "OpenAIContentFilterException",
    "RuntimeLimitError", "RuntimeError", "TypeError", "ValueError", "KeyError", "AttributeError",
    "JSONDecodeError", "ContentError", "AdditionItemMismatch", "APIError", "APIConnectionError",
    "APITimeoutError", "APIStatusError", "BadRequestError", "AuthenticationError",
    "PermissionDeniedError", "NotFoundError", "ConflictError", "UnprocessableEntityError",
    "RateLimitError", "InternalServerError", "ResponseInvalidatedException",
    "ValidationError", "APIResponseValidationError",
    "MiddlewareFailure", "ToolExecutionException", "ToolException",
})
_MODEL_ERROR_CODES = frozenset({
    "invalid_request_error", "invalid_parameter", "invalid_function_parameters", "content_filter",
    "rate_limit_exceeded", "context_length_exceeded", "model_not_found", "server_error",
    "internal_server_error", "temporarily_unavailable", "request_timeout", "too_many_requests",
    "no_capacity", "DeploymentNotFound", "NOT_FOUND",
})
_MODEL_PROVIDER_ERROR_TYPES = frozenset({
    "server_error", "too_many_requests", "forbidden", "user_error",
})


class RuntimeLimitError(RuntimeError):
    """Safe failure; a limit breach must not look like a successful action."""

    def __init__(
        self, message: str, *, code: Bound | None = None,
        observed: int | None = None, limit: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code, self.observed, self.limit = code, observed, limit


def _limit_error(code: Bound, observed: int, limit: int, message: str) -> RuntimeLimitError:
    if code not in get_args(Bound) or type(observed) is not int or type(limit) is not int:
        raise ValueError("Runtime bound diagnostics must have a fixed code and integer counters.")
    LOGGER.error(
        "Runtime bound exceeded (code=%s, observed=%d, limit=%d).",
        code, observed, limit,
        extra={"runtime.bound": code, "runtime.observed": observed, "runtime.limit": limit},
    )
    return RuntimeLimitError(message, code=code, observed=observed, limit=limit)


def log_model_failure(
    error: Exception, *, boundary: str | None = None,
    model_input_bytes: int | None = None, elapsed_ms: int | None = None,
) -> None:
    chain = []
    seen = set()
    current = error
    code, status, provider_type, numeric_code = "", 0, "unavailable", -1
    for _ in range(3):
        if id(current) in seen:
            break
        seen.add(id(current))
        name = type(current).__name__
        chain.append(name if name in _MODEL_ERROR_TYPES else "other")
        value = getattr(current, "code", None)
        if isinstance(value, str):
            code = value if value in _MODEL_ERROR_CODES else "other"
            numeric_code = -1
            if type(value) is str and len(value) <= 3 and value.isascii() and value.isdecimal():
                number = int(value)
                if 0 <= number <= 599 and value == str(number):
                    numeric_code = number
        value = vars(current).get("type")
        if value is not None:
            provider_type = (
                value if type(value) is str and value in _MODEL_PROVIDER_ERROR_TYPES else "other"
            )
        value = getattr(current, "status_code", None)
        if type(value) is int and 100 <= value <= 599:
            status = value
        if isinstance(current, RuntimeError) and current.args and isinstance(current.args[0], str):
            # The pinned provider converts SSE error events to this fixed prefix.
            message = current.args[0]
            prefix = "OpenAI streaming error: "
            if message.startswith(prefix):
                value = message[len(prefix):].split(":", 1)[0]
                code = value if value in _MODEL_ERROR_CODES else "other"
        inner = current.__cause__
        if inner is None and len(current.args) > 1 and isinstance(current.args[1], Exception):
            inner = current.args[1]
        if not isinstance(inner, Exception):
            break
        current = inner
    extra = {"model.failure.type": chain[0], "model.failure.cause_type": chain[-1],
             "model.failure.code": code or "unavailable", "model.failure.status": status,
             "model.failure.provider_type": provider_type,
             "model.failure.numeric_code": numeric_code}
    if boundary is not None:
        from .telemetry import safe_failure_details

        extra.update(safe_failure_details(error))
        extra.update({
            "runtime.failure.boundary": (
                boundary if boundary in {"hosted_loop", "model_transport"} else "missing"
            ),
            "runtime.failure.model_input_bytes": (
                model_input_bytes if type(model_input_bytes) is int else -1
            ),
            "runtime.failure.elapsed_ms": elapsed_ms if type(elapsed_ms) is int else -1,
        })
    LOGGER.error(
        "Model request failed (class=%s, cause=%s, code=%s, status=%d, "
        "provider_type=%s, numeric_code=%d).",
        chain[0], chain[-1], code or "unavailable", status, provider_type, numeric_code,
        extra=extra,
    )


def tool_failure_envelope(
    *, code: str = "tool_failed", correlation: str = "", local_cause: Mapping | None = None,
) -> str:
    from hashlib import sha256

    allowed = {"tool_failed", "tool_repeat_blocked", "tool_budget_exhausted", "diagnosis_failed"}
    error = {
        "code": code if code in allowed else "tool_failed",
        "correlation_id": sha256(correlation.encode("utf-8", errors="replace")).hexdigest()[:32],
    }
    if local_cause is not None:
        diagnostic = local_cause.get("diagnostic")
        diagnostic = diagnostic if isinstance(diagnostic, Mapping) else {}
        fields = {
            "code": (local_cause.get("code"), {
                "not_found", "invalid_arguments", "invalid_request", "infeasible", "invalid_data",
                "idempotency_conflict", "storage_error", "unknown_tool",
            }),
            "stage": (diagnostic.get("stage"), {
                "tool_lookup", "argument_validation", "tool_handler", "storage",
            }),
            "cause_type": (diagnostic.get("cause_type"), {
                "ToolError", "ValidationError", "storage_error",
            }),
            "reason": (diagnostic.get("reason"), {"unknown_job"}),
        }
        error["cause"] = {
            key: value if type(value) is str and value in values else "unavailable"
            for key, (value, values) in fields.items()
        }
    return bounded_json({
        "isError": True, "resultType": "complete", "content": [], "error": error,
    }, MAX_TOOL_FAILURE_BYTES, bound="tool_result_bytes")


def failed_tool_value(value: object) -> bool:
    if isinstance(value, list):
        return any(
            getattr(item, "exception", None)
            or (getattr(item, "type", None) == "text" and failed_tool_value(item.text))
            for item in value
        )
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return False
    return isinstance(value, Mapping) and (
        value.get("isError") is True
        or bool(value.get("error"))
        or (
            isinstance(value.get("structuredContent"), Mapping)
            and bool(value["structuredContent"].get("error"))
        )
    )


def _model_mcp_meta(properties: dict) -> bool:
    meta = properties.get("_meta")
    private = "contoso-field-agent/diagnosis"
    if isinstance(meta, Mapping) and private in meta:
        properties["_meta"] = {key: value for key, value in meta.items() if key != private}
        return True
    return False


def _model_mcp_result(value):
    from .tools_registry import _unique_pairs

    try:
        parsed = json.loads(value, object_pairs_hook=_unique_pairs) if isinstance(value, str) else value
    except (TypeError, ValueError, RecursionError):
        return value
    if not isinstance(parsed, dict):
        return value
    changed = _model_mcp_meta(parsed)
    items = parsed.get("content")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                changed |= _model_mcp_meta(item)
    if changed and isinstance(value, str):
        return json.dumps(parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return parsed if changed else value


def _model_mcp_content(content) -> None:
    # Work only on the provider-local copy; IFC labels and host audit stay intact.
    content.additional_properties.pop("_mcp_tool_result_host_payload", None)
    _model_mcp_meta(content.additional_properties)
    items = content.items or []
    previous_text = "\n".join(item.text for item in items if item.type == "text" and item.text)
    for item in items:
        _model_mcp_content(item)
    if content.type == "function_result" and items and content.result == previous_text:
        # The SDK keeps both canonical items and a backwards-compatible text mirror.
        content.result = "\n".join(item.text for item in items if item.type == "text" and item.text)
    else:
        content.result = _model_mcp_result(content.result)
    if content.type == "text":
        content.text = _model_mcp_result(content.text)


def _model_input(context) -> int:
    """Provider-local projection; preserve original transcript and host audit."""
    messages = deepcopy(context.messages)
    calls = {
        content.call_id: content.name
        for message in messages for content in message.contents
        if content.type == "function_call"
    }
    for message in messages:
        for content in message.contents:
            if content.type != "function_result":
                continue
            _model_mcp_content(content)
            value = content.result
            if not isinstance(value, str):
                continue
            try:
                from .tools_registry import (
                    _compact_knowledge_result,
                    _model_current_date_result,
                    _retrieved_diagnosis_manual,
                    _unique_pairs,
                )

                if _retrieved_diagnosis_manual(value):
                    content.result = _compact_knowledge_result(value)
                else:
                    parsed = json.loads(value, object_pairs_hook=_unique_pairs)
                    if isinstance(parsed, dict):
                        _model_current_date_result(parsed, calls.get(content.call_id))
                    content.result = json.dumps(
                        parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                    )
            except (TypeError, ValueError, KeyError, RecursionError, RuntimeLimitError):
                # Non-JSON outputs are evidence too; do not truncate them.
                continue
    encoded = bounded_json(
        [message.to_dict() for message in messages], MAX_INPUT_BYTES, bound="model_input_bytes",
    )
    for original, replacement in zip(context.messages, messages, strict=True):
        context.record_message_replacement(original, replacement)
    context.messages = messages
    return len(encoded.encode("utf-8"))


def bounded_json(value: object, limit: int, *, bound: Bound = "runtime_data_bytes") -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, RecursionError):
        raise RuntimeLimitError("Runtime data must be finite, serializable Unicode JSON.") from None
    if size > limit:
        raise _limit_error(bound, size, limit, "Runtime data exceeded its bounded size.")
    return encoded


def bounded_options(options: Mapping | None) -> dict:
    """Bound generation options; preserve only recognized access-narrowing metadata."""
    tokens = (options or {}).get("max_tokens", MAX_MODEL_TOKENS)
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 1:
        raise RuntimeLimitError("max_tokens must be a positive integer.")
    result = {
        "max_tokens": min(tokens, MAX_MODEL_TOKENS),
        "allow_multiple_tool_calls": False,
    }
    metadata = (options or {}).get("metadata")
    if isinstance(metadata, Mapping) and "field_policy" in metadata:
        if type(metadata["field_policy"]) is not str or metadata["field_policy"] not in {
            "unkeyed-read-only", "procedure-stock-only",
        }:
            raise RuntimeLimitError("The invocation policy must only narrow tool access.")
        result["metadata"] = {"field_policy": metadata["field_policy"]}
    return result


class _StreamOutputCounter:
    """Bound canonical SDK messages, not the repeated streaming envelopes.

    Only the current message remains update-shaped. Completed messages are
    finalized using the SDK's occurrence merge; response metadata and usage
    never enter the retained state. SDK imports remain optional at module load.
    """

    def __init__(self) -> None:
        from agent_framework import ChatResponse, Content

        self._completed = ChatResponse(messages=[])
        self._current = ChatResponse(messages=[])
        self._bytes = 2  # The canonical empty messages list, [].
        self._reasoning_run = None
        self._code_calls = {}
        self._barrier = Content.from_text("")
        self._pending_text = None
        self._pending_content = None
        self._pending_bytes = 0

    def _flush_text(self) -> None:
        if self._pending_text is not None:
            self._pending_content.text = self._pending_text.getvalue()
            self._pending_text = self._pending_content = None

    def _snapshot(self, message):
        from agent_framework import ChatResponse, Message
        from agent_framework._types import (
            _clear_merge_mode,
            _coalesce_function_call_occurrences,
        )

        messages = deepcopy(self._completed.messages)
        if message is not None:
            messages.append(Message(
                message.role,
                [deepcopy(item) for item in message.contents if item is not self._barrier],
                author_name=message.author_name,
                message_id=message.message_id,
            ))
        response = ChatResponse(messages=messages)
        # Text and code-interpreter runs were already folded in their original
        # order. Re-folding here would merge across removed occurrence barriers.
        _coalesce_function_call_occurrences(response)
        for item_message in response.messages:
            for content in item_message.contents:
                _clear_merge_mode(content)
        return response

    def _append_content(self, message, content) -> None:
        from agent_framework._types import (
            _code_interpreter_key,
            _has_reasoning_text_marker,
            _merge_code_interpreter_content,
            _merge_content_run,
            _model_output_kind,
        )

        previous = message.contents[-1] if message.contents else None
        merge = previous is not None and previous is not self._barrier
        merge = merge and previous.type == content.type
        if content.type == "text":
            merge = merge and (
                _model_output_kind(previous.additional_properties)
                == _model_output_kind(content.additional_properties)
            )
        elif content.type == "text_reasoning":
            run = self._reasoning_run
            if run is None or run[0] is not previous:
                run = (
                    previous,
                    bool(previous and previous.text),
                    bool(previous and _has_reasoning_text_marker(previous.additional_properties)),
                    previous.id if previous else None,
                )
            _, has_text, has_marker, run_id = run
            merge = merge and not (
                (run_id and content.id and run_id != content.id)
                or (
                    has_text and content.text
                    and has_marker != _has_reasoning_text_marker(content.additional_properties)
                )
            )
        else:
            merge = False

        if merge:
            message.contents[-1] = _merge_content_run([previous, content], content.type)
        else:
            message.contents.append(content)
        if content.type == "text_reasoning":
            self._reasoning_run = (
                message.contents[-1],
                (has_text if merge else False) or bool(content.text),
                (has_marker if merge else False)
                or _has_reasoning_text_marker(content.additional_properties),
                (run_id if merge else None) or content.id,
            )
        else:
            self._reasoning_run = None

        key = _code_interpreter_key(content)
        if key is not None:
            existing = self._code_calls.get(key)
            if existing is None:
                self._code_calls[key] = content
            else:
                _merge_code_interpreter_content(existing, content)
                message.contents.pop()
                # Preserve the original text-run boundary without retaining
                # obsolete code snapshots. Adjacent barriers need only one slot.
                if not message.contents or message.contents[-1] is not self._barrier:
                    message.contents.append(self._barrier)

    @staticmethod
    def _plain_text(content) -> bool:
        return content.type == "text" and content.to_dict(exclude={"merge_mode"}) == {
            "type": "text", "text": content.text, "additional_properties": {},
        }

    def _fast_text(self, update, contents) -> bool:
        if (
            len(contents) != 1 or update.merge_mode == "replace"
            or not self._current.messages
        ):
            return False
        message = self._current.messages[-1]
        if any(
            value is not None and value != getattr(message, field)
            for field in ("role", "author_name", "message_id")
            if (value := getattr(update, field)) is not None
        ):
            return False
        previous = message.contents[-1] if message.contents else None
        content = contents[0]
        if (
            previous is None or previous is self._barrier
            or not self._plain_text(previous) or not self._plain_text(content)
        ):
            return False
        if self._pending_content is not previous:
            self._flush_text()
            self._pending_content = previous
            self._pending_text = StringIO(previous.text)
            self._pending_text.seek(0, 2)
            self._pending_bytes = len(json.dumps(
                previous.text, ensure_ascii=False,
            ).encode("utf-8")) - 2
        size = len(json.dumps(content.text, ensure_ascii=False).encode("utf-8")) - 2
        if content.merge_mode == "replace":
            self._pending_text = StringIO(content.text)
            self._pending_text.seek(0, 2)
            self._bytes += size - self._pending_bytes
            self._pending_bytes = size
        else:
            self._pending_text.write(content.text)
            self._pending_bytes += size
            self._bytes += size
        previous.merge_mode = content.merge_mode
        return True

    def __call__(self, update):
        from agent_framework import ChatResponseUpdate, Content
        from agent_framework._types import _process_update
        from agent_framework.exceptions import AdditionItemMismatch, ContentError

        bounded_json(update.to_dict(), MAX_OUTPUT_BYTES, bound="model_stream_update_bytes")
        try:
            # Round-trip only serialized content: no provider objects, exception
            # details, mutable source references, or response-envelope history.
            contents = [
                Content.from_dict(content.to_dict()) for content in update.contents
                if content.type != "usage"
            ]
            if not self._fast_text(update, contents):
                self._flush_text()
                old = self._current.messages[-1] if self._current.messages else None
                old_identity = (
                    (old.role, old.author_name, old.message_id) if old is not None else None
                )
                start = len(old.contents) if old is not None else 0
                if update.merge_mode == "replace":
                    start = 0
                    self._reasoning_run = None
                    self._code_calls = {}
                projected = ChatResponseUpdate(
                    contents=contents, role=update.role, author_name=update.author_name,
                    message_id=update.message_id, merge_mode=update.merge_mode,
                )
                _process_update(self._current, projected)
                self._current.raw_representation = None
                if len(self._current.messages) > 1:
                    self._completed = self._snapshot(self._current.messages[0])
                    self._current.messages[:] = self._current.messages[-1:]
                    self._reasoning_run = None
                    self._code_calls = {}
                    start = 0
                message = self._current.messages[-1]
                appended = message.contents[start:]
                del message.contents[start:]
                for content in appended:
                    self._append_content(message, content)
                identity = (message.role, message.author_name, message.message_id)
                if contents or update.merge_mode == "replace" or (
                    message.contents and identity != old_identity
                ):
                    response = self._snapshot(message)
                    self._bytes = len(bounded_json(
                        [item.to_dict() for item in response.messages], MAX_OUTPUT_BYTES,
                        bound="model_stream_total_bytes",
                    ).encode("utf-8"))
        except (TypeError, ValueError, RecursionError, ContentError, AdditionItemMismatch):
            raise RuntimeLimitError("Model output cannot be safely accumulated as Unicode JSON.") \
                from None
        if self._bytes > MAX_OUTPUT_BYTES:
            raise _limit_error(
                "model_stream_total_bytes", self._bytes, MAX_OUTPUT_BYTES,
                "Model output exceeded its bounded size.",
            )
        return update


def model_middleware(model: str, *, cloud: bool = False, local_reasoning_off: bool = False):
    from agent_framework import ChatMiddleware

    class ModelBounds(ChatMiddleware):
        async def process(self, context, call_next):
            turn = context.kwargs.pop(RUNTIME_TURN_KEY, None)
            if turn is not None:
                turn.model_input_bytes = -1
            if cloud:
                size = _model_input(context)
            else:
                size = len(bounded_json(
                    [message.to_dict() for message in context.messages], MAX_INPUT_BYTES,
                    bound="model_input_bytes",
                ).encode("utf-8"))
            options = dict(context.options or {})
            options.update(bounded_options(options))
            if local_reasoning_off:
                body = options.get("extra_body", {})
                if not isinstance(body, Mapping):
                    raise RuntimeLimitError("Local model extra_body must be a mapping.")
                template = body.get("chat_template_kwargs", {})
                if not isinstance(template, Mapping):
                    raise RuntimeLimitError("Local chat_template_kwargs must be a mapping.")
                options["extra_body"] = {
                    **body, "chat_template_kwargs": {**template, "enable_thinking": False},
                }
            options["model"] = model
            final = turn is not None and turn.stop_tools
            if final:
                from agent_framework import MiddlewareFailure

                if turn.final_requested:
                    raise MiddlewareFailure("The bounded tool-less final request was exhausted.")
                turn.final_requested = True
                options.update({"tools": [], "tool_choice": "none"})
            if turn is not None:
                turn.model_input_bytes = size
                turn.model_started = perf_counter()
            if cloud:
                context.client.field_failure_context = {
                    "model_input_bytes": size, "started": perf_counter(),
                }
            context.options = options

            if context.stream:
                context.stream_transform_hooks.append(_StreamOutputCounter())
                if cloud:
                    from agent_framework import ChatResponse

                    from .tools_registry import _configured_diagnosis_context

                    # A finalized rewrite must precede both automatic invocation
                    # and host streaming; otherwise the recorded arguments lie.
                    def sourced_result(response):
                        result = _configured_diagnosis_context(
                            response, turn.receipts["passages"] if turn is not None else {},
                        )
                        bounded_json(
                            [message.to_dict() for message in result.messages], MAX_OUTPUT_BYTES,
                            bound="model_output_bytes",
                        )
                        return result

                    context.stream_buffer_updates = True
                    context.stream_result_to_updates = ChatResponse.to_updates
                    context.stream_result_hooks.append(sourced_result)
                if final:
                    def no_tools(update):
                        from agent_framework import MiddlewareFailure

                        if any(item.type == "function_call" for item in update.contents):
                            raise MiddlewareFailure("The tool-less final request returned a tool call.")
                        return update

                    context.stream_transform_hooks.append(no_tools)
            await call_next()
            if not context.stream:
                if cloud:
                    from .tools_registry import _configured_diagnosis_context

                    context.result = _configured_diagnosis_context(
                        context.result, turn.receipts["passages"] if turn is not None else {},
                    )
                if final and any(
                    item.type == "function_call"
                    for message in context.result.messages for item in message.contents
                ):
                    from agent_framework import MiddlewareFailure

                    raise MiddlewareFailure("The tool-less final request returned a tool call.")
                bounded_json(
                    [message.to_dict() for message in context.result.messages], MAX_OUTPUT_BYTES,
                    bound="model_output_bytes",
                )

    return ModelBounds()


def bounded_tool_result(result, *, local_diagnostics: bool = False) -> str:
    # Preserve the canonical MCP result, including isError and structuredContent.
    value = result.model_dump(mode="json", exclude_none=True, by_alias=True)
    if failed_tool_value(value):
        if local_diagnostics:
            structured = value.get("structuredContent")
            cause = structured.get("error") if isinstance(structured, Mapping) else None
            safe = tool_failure_envelope(local_cause=cause if isinstance(cause, Mapping) else {})
            LOGGER.warning(
                "Local tool failure (vetted cause only).",
                extra={"runtime.tool_failure.cause": json.loads(safe)["error"]["cause"]},
            )
            return safe
        return tool_failure_envelope()
    return bounded_json(
        value, MAX_TOOL_RESULT_BYTES,
        bound="tool_result_bytes",
    )
