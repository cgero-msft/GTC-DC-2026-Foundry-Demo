"""Shared stage switch and request-scoped Agent Framework factory."""

from __future__ import annotations

import json
import os
from importlib.resources import files

RUNTIME = "cloud"
RUNTIME = os.environ.get("FIELD_RUNTIME", RUNTIME)


def _local_action_guard():
    from agent_framework import AgentMiddleware

    from .bounds import MAX_INPUT_BYTES, RuntimeLimitError, bounded_json

    class LocalActions(AgentMiddleware):
        async def process(self, context, call_next):
            bounded_json([message.to_dict() for message in context.messages], MAX_INPUT_BYTES)
            for message in context.messages:
                if message.role != "user" or not message.text:
                    continue
                try:
                    value = json.loads(message.text)
                except (ValueError, TypeError, RecursionError):
                    continue
                if isinstance(value, dict) and value.get("type") == "contoso.field.outbox":
                    raise RuntimeLimitError(
                        "Queued-action replay is unavailable locally; Phase 9 is not implemented."
                    )
            await call_next()

    return LocalActions()


def build_agent(*, local_reasoning: bool | None = None, local_control_client=None,
                local_control_instruction_resource: str | None = None,
                local_answer_rules: bool = False, local_answer_observer=None):
    """Build without connecting; local answer rules are an explicit non-control opt-in."""
    from .bounds import MAX_MODEL_TOKENS
    from .clients import ConfigurationError
    from .tools_registry import (
        cloud_diagnosis_guards,
        cloud_diagnosis_mode,
        cloud_tools,
        local_tools,
        read_only_cloud_guard,
        validate_cloud_configuration,
    )

    if RUNTIME not in {"cloud", "local"}:
        raise ConfigurationError("FIELD_RUNTIME must be cloud or local.")
    if local_reasoning is not None and (
        type(local_reasoning) is not bool or RUNTIME != "local"
    ):
        raise ConfigurationError("Explicit reasoning comparison requires local runtime and a bool.")
    control = local_control_client is not None or local_control_instruction_resource is not None
    if type(local_answer_rules) is not bool or local_answer_rules and (
        RUNTIME != "local" or control
    ):
        raise ConfigurationError("Local answer rules require the non-control local runtime.")
    if local_answer_observer is not None and (
        not local_answer_rules or not callable(local_answer_observer)
    ):
        raise ConfigurationError("A local answer observer requires enabled local answer rules.")
    if control and (
        RUNTIME != "local" or local_control_client is None
        or local_control_instruction_resource != "instructions.md" or local_reasoning is not None
    ):
        raise ConfigurationError("The control requires local tools, an explicit client and V26 resource.")
    if RUNTIME == "local":
        from .clients import local_client

        tools = local_tools()
    else:
        validate_cloud_configuration()
        from .clients import cloud_client


    try:
        from agent_framework import Agent
    except ImportError:
        raise ConfigurationError("The pinned Agent Framework dependencies are required.") from None

    instruction_file = "local_instructions.md" if RUNTIME == "local" else "instructions.md"
    if control:
        instruction_file = local_control_instruction_resource
    instructions = files("field_agent").joinpath(instruction_file).read_text(encoding="utf-8")
    from diagnosis_cache.demo_clock import today_statement

    instructions = today_statement() + "\n\n" + instructions
    if local_answer_rules:
        from .local_answers_runtime import LOCAL_ANSWER_INSTRUCTIONS

        instructions = today_statement() + "\n\n" + LOCAL_ANSWER_INSTRUCTIONS
    if RUNTIME == "local":
        client = local_control_client if control else (
            local_client() if local_reasoning is None else local_client(reasoning=local_reasoning)
        )
    else:
        client = cloud_client()
        tools = cloud_tools(client.field_credential)
    if RUNTIME == "local":
        middleware = [_local_action_guard()]
    else:
        from .streaming import hosted_argument_snapshots

        middleware = [hosted_argument_snapshots()]
        if cloud_diagnosis_mode()[1]:
            middleware.append(read_only_cloud_guard())
        middleware.extend(cloud_diagnosis_guards())
    built = Agent(
        client=client,
        id="contoso-field-agent",
        name="contoso-field-agent",
        instructions=instructions,
        tools=tools,
        middleware=middleware,
        default_options={
            "store": False,
            "temperature": 1.0,
            "top_p": 0.95,
            "max_tokens": MAX_MODEL_TOKENS,
            "allow_multiple_tool_calls": False,
        },
    )
    if local_answer_rules:
        from .local_answers_runtime import wrap_local_agent

        return wrap_local_agent(built, observer=local_answer_observer)
    return built
