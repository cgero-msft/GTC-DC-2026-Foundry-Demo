"""Project authoritative argument snapshots onto append-only hosting events."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import TYPE_CHECKING

from .bounds import CLOUD_INVOCATION_LIMITS, MAX_INPUT_BYTES, RuntimeLimitError, _limit_error

if TYPE_CHECKING:
    from agent_framework import AgentResponseUpdate, Content


class ArgumentSnapshots:
    """Transform response metadata only; never alter execution or approval inputs."""

    def __init__(self) -> None:
        self.pending: dict[str, tuple[str | None, str]] = {}

    def __call__(self, update: AgentResponseUpdate) -> AgentResponseUpdate:
        contents: list[Content] = []
        changed = False
        for content in update.contents:
            if content.type == "function_result" and content.call_id is not None:
                self.pending.pop(content.call_id, None)
            if content.type != "function_call" or content.call_id is None:
                contents.append(content)
                continue
            arguments = content.arguments
            if arguments is None:
                contents.append(content)
                continue
            if isinstance(arguments, Mapping):
                try:
                    text = json.dumps(dict(arguments), allow_nan=False)
                except (TypeError, ValueError, RecursionError):
                    raise RuntimeLimitError("Function arguments cannot be serialized.") from None
            elif isinstance(arguments, str):
                text = arguments
            else:
                raise RuntimeLimitError("Function arguments have an unsupported snapshot type.")
            name, previous = self.pending.get(content.call_id, (content.name, ""))
            if name != content.name:
                raise RuntimeLimitError("Function call identity changed during streaming.")
            if content.merge_mode == "replace":
                if not text.startswith(previous):
                    raise RuntimeLimitError("Function argument replacement diverged from its stream.")
                delta = text[len(previous):]
                current = text
                changed = True
                if delta:
                    transformed = copy.deepcopy(content)
                    transformed.arguments = delta
                    transformed.merge_mode = "append"
                    contents.append(transformed)
            else:
                current = previous + text
                contents.append(content)
            try:
                size = len(current.encode("utf-8"))
            except UnicodeError:
                raise RuntimeLimitError("Function arguments must contain valid Unicode.") from None
            if size > MAX_INPUT_BYTES:
                raise _limit_error(
                    "streamed_arguments_bytes", size, MAX_INPUT_BYTES,
                    "Streamed function arguments exceeded their size limit.",
                )
            self.pending[content.call_id] = (name, current)
            if len(self.pending) > CLOUD_INVOCATION_LIMITS["max_function_calls"]:
                raise _limit_error(
                    "pending_function_calls", len(self.pending),
                    CLOUD_INVOCATION_LIMITS["max_function_calls"],
                    "Too many outstanding streamed function calls.",
                )
        if not changed:
            return update
        transformed = copy.deepcopy(update)
        transformed.contents = contents
        return transformed


def hosted_argument_snapshots():
    from agent_framework import AgentMiddleware

    class HostedArgumentSnapshots(AgentMiddleware):
        async def process(self, context, call_next):
            if context.stream:
                context.stream_transform_hooks.append(ArgumentSnapshots())
            await call_next()

    return HostedArgumentSnapshots()
