"""Runtime-selected clients. Importing this module never authenticates or connects."""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import AsyncExitStack
from time import perf_counter
from typing import NoReturn
from urllib.parse import urlsplit


class ConfigurationError(RuntimeError):
    """A safe, client-visible configuration error without configuration values."""


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigurationError(f"{name} must be configured.")
    return value


def _project_endpoint(config=None) -> str:
    # Read the platform's reserved variable, but never define one ourselves.
    endpoint = (
        config.project_endpoint
        if config is not None and config.is_hosted
        else os.environ.get("AZURE_AI_PROJECT_ENDPOINT")
        or os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
    )
    if not endpoint:
        raise ConfigurationError("AZURE_AI_PROJECT_ENDPOINT must be configured.")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ConfigurationError("A keyless HTTPS Foundry project endpoint is required.") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".services.ai.azure.com")
        or not parsed.path.startswith("/api/projects/")
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or port not in {None, 443}
    ):
        raise ConfigurationError("A keyless HTTPS Foundry project endpoint is required.")
    return endpoint.rstrip("/")


def hosting_config():
    try:
        from azure.ai.agentserver.core import AgentConfig
    except ImportError:
        raise ConfigurationError(
            "The pinned Phase 7 agent/hosting dependencies are required."
        ) from None
    return AgentConfig.from_env()


def credential(config=None):
    """Return one explicitly owned async credential; never fall back in hosting."""
    config = hosting_config() if config is None else config
    try:
        from azure.identity.aio import DefaultAzureCredential, ManagedIdentityCredential
    except ImportError:
        raise ConfigurationError("The pinned Azure Identity dependency is required.") from None
    if config.is_hosted:
        return ManagedIdentityCredential(
            client_id=required("FOUNDRY_AGENT_INSTANCE_CLIENT_ID")
        )
    return DefaultAzureCredential()


def _foundry_client(model_variable: str):
    from .bounds import CLOUD_INVOCATION_LIMITS, model_middleware
    from .telemetry import Lifecycle

    config = hosting_config()
    endpoint = _project_endpoint(config)
    model = required(model_variable)
    try:
        from agent_framework.foundry import FoundryChatClient
        from azure.ai.agentserver.core import get_request_context
        from azure.core.credentials_async import AsyncTokenCredential
    except ImportError:
        raise ConfigurationError(
            "The pinned Phase 7 agent/hosting dependencies are required."
        ) from None
    raw_credential = credential(config)
    lifecycle = Lifecycle()

    class ObservedCredential(AsyncTokenCredential):
        field_lifecycle = lifecycle

        async def get_token(self, *args, **kwargs):
            token = await raw_credential.get_token(*args, **kwargs)
            lifecycle.mark("credential_acquired")
            return token

        def __getattr__(self, name):
            value = getattr(raw_credential, name)
            if name == "get_token_info":
                async def observed(*args, **kwargs):
                    token = await value(*args, **kwargs)
                    lifecycle.mark("credential_acquired")
                    return token

                return observed
            return value

        async def close(self):
            await raw_credential.close()

    owned_credential = ObservedCredential()

    class OwnedFoundryClient(FoundryChatClient):
        def _handle_request_error(self, ex: Exception) -> NoReturn:
            from .bounds import log_model_failure

            failure = getattr(self, "field_failure_context", {})
            if failure:
                log_model_failure(
                    ex, boundary="model_transport", model_input_bytes=failure["model_input_bytes"],
                    elapsed_ms=max(0, int((perf_counter() - failure["started"]) * 1000)),
                )
            else:
                log_model_failure(ex)
            super()._handle_request_error(ex)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            # The pinned SDK owns two independent transports, not the credential.
            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(owned_credential.close)
                cleanup.push_async_callback(self.project_client.close)
                cleanup.push_async_callback(self.client.close)
            lifecycle.report_missing()

    try:
        client = OwnedFoundryClient(
            project_endpoint=endpoint,
            model=model,
            credential=owned_credential,
            default_headers=get_request_context().platform_headers(),
            middleware=[model_middleware(model, cloud=True)],
            function_invocation_configuration=(
                {"enabled": False}
                if model_variable == "ROUTER_DEPLOYMENT"
                else dict(CLOUD_INVOCATION_LIMITS)
            ),
        )
        # This is the actual OpenAI SDK transport, not an arbitrary provider option.
        client.client = client.client.with_options(timeout=30.0, max_retries=0)

        async def request_sent(_request):
            lifecycle.mark("first_request_sent")

        client.client._client.event_hooks.setdefault("request", []).append(request_sent)
    except (ValueError, TypeError, RuntimeError):
        # Credential construction has not performed I/O or opened a transport.
        raise ConfigurationError("The Foundry client could not be configured.") from None
    client.field_credential = owned_credential
    return client


def cloud_client():
    return _foundry_client("AZURE_AI_MODEL_DEPLOYMENT_NAME")


def router_client():
    return _foundry_client("ROUTER_DEPLOYMENT")


def _reasoning_on():
    from agent_framework import ChatMiddleware

    class ReasoningOn(ChatMiddleware):
        async def process(self, context, call_next):
            options = dict(context.options or {})
            body = options.get("extra_body", {})
            template = body.get("chat_template_kwargs", {}) if isinstance(body, Mapping) else None
            if not isinstance(template, Mapping):
                raise ConfigurationError("Local chat_template_kwargs must be a mapping.")
            context.options = {
                **options, "extra_body": {
                    **body, "chat_template_kwargs": {**template, "enable_thinking": True},
                },
            }
            await call_next()

    return ReasoningOn()


def _foundry_local_options(options):
    result = dict(options)
    body = result.get("extra_body", {})
    if not isinstance(body, Mapping):
        raise ConfigurationError("Local model extra_body must be a mapping.")
    body = dict(body)
    if any(key in body for key in ("model", "messages", "tools")):
        raise ConfigurationError("Foundry Local extra_body must not override model, messages or tools.")
    for values in (result, body):
        if any(key in values for key in (
            "chat_template_kwargs", "reasoning_effort", "reasoning", "enable_thinking",
        )):
            raise ConfigurationError(
                "A per-request Foundry Local reasoning mechanism has not been verified."
            )
        if any(key in values for key in ("audio", "modalities")):
            raise ConfigurationError("The Foundry Local comparison permits text only.")
        values.pop("tool_choice", None)
        values.pop("top_k", None)
    if body or "extra_body" in result:
        result["extra_body"] = body
    return result


class _NativeVisibleText:
    """Hide reasoning, retaining only partial tags rather than private text."""

    def __init__(self, *, implicit: bool):
        self.implicit = implicit
        self.depth = 0
        self.pending = ""
        self.hidden = False
        self.started = False

    def separate_reasoning(self):
        self.hidden = True
        self.implicit = False

    def feed(self, text):
        self.pending += text
        visible = []
        tags = ("<think>", "</think>")
        while self.pending:
            matches = [(self.pending.find(tag), tag) for tag in tags if tag in self.pending]
            if matches:
                index, tag = min(matches)
                prefix = self.pending[:index]
                if self.implicit or self.depth:
                    self.hidden |= bool(prefix)
                else:
                    visible.append(prefix)
                self.pending = self.pending[index + len(tag):]
                self.hidden = True
                if tag == "<think>":
                    self.depth += 1
                else:
                    self.depth = max(0, self.depth - 1)
                    self.implicit = False
                continue
            keep = max((
                size for tag in tags for size in range(1, len(tag))
                if self.pending.endswith(tag[:size])
            ), default=0)
            prefix = self.pending[:-keep] if keep else self.pending
            self.pending = self.pending[-keep:] if keep else ""
            if self.implicit or self.depth:
                self.hidden |= bool(prefix)
            else:
                visible.append(prefix)
            break
        text = "".join(visible)
        if not self.started:
            text = text.lstrip()
            self.started = bool(text)
        return text

    def metadata(self):
        return {
            "field_tool_calling": "sdk-native",
            "field_reasoning_policy": "hidden-inline-and-separate",
            "field_reasoning_hidden": self.hidden,
            "field_reasoning_unclosed": bool(self.implicit or self.depth or self.pending),
        }


def _native_local_response(client, response, *, model, stream):
    # Qwen 3.5's template may supply the opening tag outside returned content.
    visible = _NativeVisibleText(implicit=model.lower().startswith("qwen3.5"))

    def contents(items, raw=None):
        sources = [raw, *(item.raw_representation for item in items)]
        for source in sources:
            for choice in getattr(source, "choices", [source]):
                body = getattr(choice, "delta", None) or getattr(choice, "message", None)
                if any(getattr(body, name, None) for name in (
                    "reasoning_content", "reasoning_details",
                )):
                    visible.separate_reasoning()
        if any(item.type in {"text_reasoning", "reasoning"} for item in items):
            visible.separate_reasoning()
        safe = []
        for item in items:
            if item.type in {"text_reasoning", "reasoning"}:
                continue
            if item.type == "text":
                item.text = visible.feed(item.text or "")
                item.raw_representation = None
                if not item.text:
                    continue
            elif item.type != "function_call":
                item.raw_representation = None
            # Native calls, IDs, argument deltas and their SDK metadata stay intact.
            safe.append(item)
        return safe

    if stream:
        async def native_stream():
            async with response:
                async for update in response:
                    choices = getattr(update.raw_representation, "choices", [])
                    if len(choices) > 1 or any(choice.index != 0 for choice in choices):
                        raise ConfigurationError("The native local profile requires one response choice.")
                    update.contents = contents(update.contents, update.raw_representation)
                    update.raw_representation = None
                    update.additional_properties.update(visible.metadata())
                    yield update

        return client._build_response_stream(native_stream())

    async def native_response():
        result = await response
        if len(result.messages) != 1:
            raise ConfigurationError("The native local profile requires one response choice.")
        for message in result.messages:
            message.contents = contents(message.contents, message.raw_representation)
            message.raw_representation = None
        result.raw_representation = None
        result.additional_properties.update(visible.metadata())
        return result

    return native_response()


def local_client(*, reasoning: bool | None = None):
    """Create an owned, bounded loopback transport; never discover or load a model."""
    from .bounds import CLOUD_INVOCATION_LIMITS, model_middleware

    if reasoning is not None and type(reasoning) is not bool:
        raise ConfigurationError("Explicit local reasoning must be a bool or unset.")
    model = required("LOCAL_LLM_MODEL")
    endpoint = required("LOCAL_LLM_BASE_URL")
    backend = os.environ.get("LOCAL_LLM_BACKEND", "llamacpp")
    if backend not in {"llamacpp", "foundrylocal"}:
        raise ConfigurationError("LOCAL_LLM_BACKEND must be llamacpp or foundrylocal.")
    native_value = os.environ.get("LOCAL_LLM_NATIVE_TOOLS", "0")
    if native_value not in {"0", "1"}:
        raise ConfigurationError("LOCAL_LLM_NATIVE_TOOLS must be 0, 1 or unset.")
    native = native_value == "1"
    if native and backend != "foundrylocal":
        raise ConfigurationError("LOCAL_LLM_NATIVE_TOOLS requires the foundrylocal backend.")
    if reasoning is not None and backend == "foundrylocal":
        raise ConfigurationError(
            "A per-request Foundry Local reasoning mechanism has not been verified; "
            "leave reasoning unset to use the service as it is."
        )
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        raise ConfigurationError(
            "LOCAL_LLM_BASE_URL must be a loopback HTTP /v1 endpoint."
        ) from None
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") != "/v1"
        or port is None
        or not 1 <= port <= 65535
        or any(char.isspace() for char in endpoint)
    ):
        raise ConfigurationError(
            "LOCAL_LLM_BASE_URL must be a numeric loopback HTTP /v1 endpoint with a port."
        )
    try:
        from agent_framework.openai import OpenAIChatCompletionClient
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient
    except ImportError:
        raise ConfigurationError("The pinned Agent Framework OpenAI dependency is required.") from None

    template = None
    if backend == "foundrylocal" and not native:
        from .qwen_client_parser import QWEN_VARIANTS, QwenTemplate

        if model in QWEN_VARIANTS:
            try:
                template = QwenTemplate(
                    os.environ.get("LOCAL_LLM_CHAT_TEMPLATE") or None, model=model,
                    sha256=os.environ.get("LOCAL_LLM_CHAT_TEMPLATE_SHA256") or None,
                )
            except (OSError, ValueError, StopIteration):
                raise ConfigurationError(
                    "An exact reviewed Qwen variant and cached chat template are required "
                    "for client-parsed tools."
                ) from None

    class OwnedLocalClient(OpenAIChatCompletionClient):
        def _prepare_options(self, messages, options):
            if backend == "foundrylocal":
                options = _foundry_local_options(options)
            result = super()._prepare_options(messages, options)
            if backend == "foundrylocal":
                result = _foundry_local_options(result)
                if native and result.get("n", 1) != 1:
                    raise ConfigurationError("The native local profile requires one response choice.")
                for message in result.get("messages", []):
                    content = message.get("content")
                    if content is not None and not isinstance(content, str) and (
                        not isinstance(content, list)
                        or any(
                            not isinstance(item, Mapping) or item.get("type") != "text"
                            for item in content
                        )
                    ):
                        raise ConfigurationError("The Foundry Local comparison permits text only.")
                if template is not None:
                    if result.get("n", 1) != 1:
                        raise ConfigurationError("The Qwen parser requires one response choice.")
                    try:
                        result = template.prepare(result)
                    except (ValueError, TypeError, KeyError):
                        raise ConfigurationError(
                            "The Qwen client-parsed request cannot match the cached template."
                        ) from None
            return result

        def _record_parser_event(self, event):
            self.field_parser_events.append(event)
            observer = self.field_parser_observer
            if observer is not None:
                observer(dict(event))

        def _inner_get_response(self, *, messages, options, stream=False, **kwargs):
            if native:
                return _native_local_response(
                    self, super()._inner_get_response(
                        messages=messages, options=options, stream=stream, **kwargs,
                    ), model=model, stream=stream,
                )
            if template is None:
                return super()._inner_get_response(
                    messages=messages, options=options, stream=stream, **kwargs,
                )
            from agent_framework import ChatResponseUpdate, Content

            from .qwen_client_parser import CALL_MODE, QwenCallParser

            tools = self._prepare_tools_for_openai(options.get("tools")).get("tools", [])
            parser = QwenCallParser(tools, self._record_parser_event)
            response = super()._inner_get_response(
                messages=messages, options=options, stream=stream, **kwargs,
            )

            def contents(items):
                safe = []
                for item in items:
                    if item.type == "text":
                        text = parser.feed(item.text or "")
                        if text:
                            safe.append(Content.from_text(text, additional_properties=dict(CALL_MODE)))
                    elif item.type == "usage":
                        safe.append(Content.from_usage(usage_details=item.usage_details))
                    elif item.type == "function_call":
                        parser.refuse_native(item.to_dict())
                    # Reasoning/provider objects never reach answer text or its raw representation.
                return safe

            def finish(reason=None):
                tail, calls = parser.finish(incomplete=reason == "length")
                safe = [Content.from_text(tail, additional_properties=dict(CALL_MODE))] if tail else []
                safe.extend(Content.from_function_call(
                    call["call_id"], call["name"], arguments=call["arguments"],
                    id=call["call_id"], additional_properties=dict(CALL_MODE),
                ) for call in calls)
                return safe, bool(calls)

            if stream:
                async def parsed_stream():
                    last = None
                    async for update in response:
                        choices = getattr(update.raw_representation, "choices", [])
                        if len(choices) > 1 or any(choice.index != 0 for choice in choices):
                            raise ConfigurationError("The Qwen parser requires one response choice.")
                        last = update
                        yield ChatResponseUpdate(
                            contents=contents(update.contents), role=update.role,
                            model=update.model, response_id=update.response_id,
                            message_id=update.message_id, created_at=update.created_at,
                            additional_properties={**update.additional_properties, **CALL_MODE},
                        )
                    safe, has_calls = finish(last.finish_reason if last else None)
                    yield ChatResponseUpdate(
                        contents=safe, role="assistant", model=model,
                        response_id=last.response_id if last else None,
                        message_id=last.message_id if last else None,
                        finish_reason="tool_calls" if has_calls else (
                            last.finish_reason if last else "stop"
                        ), additional_properties=dict(CALL_MODE),
                    )

                return self._build_response_stream(parsed_stream())

            async def parsed_response():
                result = await response
                if len(result.messages) != 1:
                    raise ConfigurationError("The Qwen parser requires one response choice.")
                message = result.messages[0]
                safe = contents(message.contents)
                final, has_calls = finish(result.finish_reason)
                message.contents = [*safe, *final]
                result.raw_representation = None
                result.additional_properties.update(CALL_MODE)
                if has_calls:
                    result.finish_reason = "tool_calls"
                return result

            return parsed_response()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            await self.client.close()

    # Use the OpenAI SDK's own HTTP client (3.37 uses httpx2, not httpx).
    # No proxy, redirect, Azure routing, ambient identity, or automatic retry.
    timeout = 120.0 if native else 30.0
    transport = AsyncOpenAI(
        base_url=endpoint,
        api_key="local",
        organization="",
        project="",
        timeout=timeout,
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(
            trust_env=False, follow_redirects=False, timeout=timeout
        ),
    )
    middleware = [model_middleware(
        model, local_reasoning_off=backend == "llamacpp" and not reasoning,
    )]
    if reasoning:
        middleware.append(_reasoning_on())
    client = OwnedLocalClient(
        model=model,
        async_client=transport,
        middleware=middleware,
        function_invocation_configuration=dict(CLOUD_INVOCATION_LIMITS),
    )
    if native:
        client.field_tool_calling = "sdk-native"
        client.field_reasoning_policy = "hidden-inline-and-separate"
    elif template is not None:
        from collections import deque

        client.field_tool_calling = "client-parsed"
        client.field_parser_events = deque(maxlen=256)
        client.field_parser_observer = None
        client.field_parser_source = {
            "model": model, "path": str(template.path), "sha256": template.sha256,
            "literal_source_lines": template.source_lines,
        }
    return client
