"""Loopback FieldConsole, restricted to 127.0.0.1:8765.

Factories/controllers are injected without constructing an agent, model or
microphone at import. Only an explicit CLOUD turn loads the hosted client.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import aclosing, asynccontextmanager, nullcontext
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from starlette.requests import Request

from field_agent.envelope import citation_envelope

from .voice import VoiceAdapter

HOST = "127.0.0.1"
PORT = 8765
MODEL_IDS = frozenset({"nano", "lightning", "foundrylocal"})
STATIC = Path(__file__).with_name("static")
ROOT = Path(__file__).resolve().parents[2]
CLOUD_BLOCKED = "CLOUD is blocked: configure a keyless AZURE_AI_PROJECT_ENDPOINT."
_SECRET = re.compile(
    r"(?i)(bearer\s+\S+|(?:AccountKey|SharedAccessSignature|password|"
    r"api[_-]?key|access[_-]?token|connection[_-]?string)[\"']?\s*[=:]\s*[\"']?[^\s,;]+)"
)
_SECRET_KEYS = frozenset(
    {"authorization", "credential", "credentials", "password", "token", "access_token",
     "api_key", "accountkey", "connection_string", "connectionstring", "secret"}
)


def _public(value, depth=0):
    if depth > 8:
        return "[truncated]"
    if isinstance(value, str):
        return _SECRET.sub("[redacted]", value[:24_000])
    if isinstance(value, Mapping):
        return {
            str(k): _public(v, depth + 1)
            for k, v in list(value.items())[:128]
            if str(k).casefold() not in _SECRET_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_public(item, depth + 1) for item in value[:128]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[unavailable]"


async def _resolve(value):
    return await value if inspect.isawaitable(value) else value


def _local_runtime():
    # Reading this module's literal is intentional; never set FIELD_RUNTIME here.
    from field_agent import agent

    return agent.RUNTIME == "local"


def _agent_factory():
    from field_agent.agent import build_agent

    return build_agent()


def _outbox():
    from .outbox import list_items

    directory = Path(os.environ.get("OUTBOX_DIR", ROOT / "data" / "cache" / "outbox")).resolve()
    outputs = ROOT
    if not directory.is_relative_to(outputs):
        raise ValueError("Outbox must be inside this repository.")
    return list_items(directory / "outbox.db")


class LoopbackPolicy:
    """Validate before routes/body parsing; no wildcard CORS or proxy trust."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers", [])
        hosts = [v.decode("latin1") for k, v in headers if k.lower() == b"host"]
        origins = [v.decode("latin1") for k, v in headers if k.lower() == b"origin"]
        host_ok = len(hosts) == 1 and hosts[0] in {f"{HOST}:{PORT}", f"localhost:{PORT}"}
        origin_ok = len(origins) <= 1 and (
            not origins or (host_ok and origins[0] == f"http://{hosts[0]}")
        )
        fetch_site = next((v for k, v in headers if k.lower() == b"sec-fetch-site"), b"")
        api = scope.get("path", "").startswith("/api/")
        mutation = scope.get("method", "GET") not in {"GET", "HEAD"}
        if (
            not host_ok
            or not origin_ok
            or scope.get("scheme") != "http"
            or (api and fetch_site not in {b"", b"same-origin", b"none"})
            or (mutation and (not api or len(origins) != 1))
        ):
            from starlette.responses import JSONResponse

            await JSONResponse({"error": "Loopback same-origin request required."}, status_code=403)(
                scope, receive, send
            )
            return

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                    (b"content-security-policy",
                     (b"default-src 'self'; script-src 'self'; style-src 'self'; "
                     b"connect-src 'self'; img-src 'self'; font-src 'self'; "
                     b"object-src 'none'; base-uri 'none'; frame-ancestors 'none'")),
                ]
            await send(message)

        await self.app(scope, receive, secure_send)


def build_app(
    run_factory=None,
    model_controller=None,
    voice_adapter=None,
    *,
    outbox_reader=None,
    cloud_factory=None,
    telemetry_factory=None,
    native_runtime=None,
    floor_runner=None,
    floor_status=None,
    floor_capture=None,
    floor_voice_adapter=None,
    floor_voice_observer=None,
):
    """Build without authenticating, probing connectivity or starting runtimes."""
    from fastapi import FastAPI
    from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response

    if native_runtime is not None:
        if model_controller is not None or voice_adapter is not None or floor_voice_adapter is not None:
            raise ValueError("Supply the native runtime or separate controller/voice resources, not both.")
        model_controller = native_runtime.model_controller
        voice_adapter = native_runtime.voice_adapter
    voice = voice_adapter if voice_adapter is not None else VoiceAdapter()
    from .floor_speech import SpeechPreviews

    floor_previews = SpeechPreviews()
    factory = run_factory or _agent_factory
    reader = outbox_reader or _outbox

    class State:
        active = None
        tasks: set[asyncio.Task]

        def __init__(self):
            self.tasks = set()
            self.turns = 0
            self.cloud = None
            self.cloud_model = None
            self.cloud_usage = None
            self.telemetry = None
            self.telemetry_error = ""
            self.session_id = uuid4().hex

        def claim(self, kind):
            if self.active is not None:
                return False
            self.active = kind
            return True

    state = State()

    def cloud_status():
        from field_agent.clients import ConfigurationError, _project_endpoint

        try:
            endpoint = _project_endpoint() if cloud_factory is None else None
            if (
                cloud_factory is None and state.cloud is not None
                and endpoint != getattr(state.cloud, "endpoint", None)
            ):
                return False, "CLOUD configuration changed; restart the console explicitly."
        except ConfigurationError:
            return False, CLOUD_BLOCKED
        return True, (
            "CLOUD is configured, not preflighted. An explicit CLOUD turn authenticates "
            "and calls the hosted agent; usage may incur charges."
        )

    async def model_status():
        if model_controller is None:
            return {
                "readiness": "BLOCKED",
                "current_model": None,
                "provider": None,
                "runtime": None,
                "reason": "No approved local model controller is configured.",
                "targets": {},
            }
        try:
            status = await _resolve(model_controller.status())
            if not isinstance(status, Mapping):
                raise TypeError("Invalid controller status.")
            status = dict(_public(status))
            targets = status.get("targets", {})
            if isinstance(targets, list):
                status["targets"] = {
                    target["id"]: target for target in targets
                    if isinstance(target, dict) and target.get("id") in MODEL_IDS
                }
            return status
        except Exception:  # noqa: BLE001 - injected backend diagnostics must remain private.
            return {"readiness": "BLOCKED", "reason": "Local model status cannot be verified.",
                    "targets": {}, "current_model": None, "provider": None, "runtime": None}

    async def readiness():
        model = await model_status()
        local = run_factory is not None or _local_runtime()
        cloud_ready, cloud_reason = cloud_status()
        reason = ""
        if not local:
            reason = "LOCAL is blocked: the shared agent literal is not local. Stage approval is pending."
        elif model.get("readiness") != "READY":
            reason = model.get("reason") or "The local model is not ready."
        elif state.telemetry_error:
            reason = state.telemetry_error
        voice_status = _public(await _resolve(voice.availability()))
        return {
            "chat_ready": not reason,
            "reason": reason,
            "runtime": "LOCAL" if local else "BLOCKED",
            "cloud_ready": cloud_ready,
            "cloud_reason": cloud_reason,
            "cloud": {"model": state.cloud_model, "provider": None, "tokens": state.cloud_usage,
                      "readiness": "CONFIGURED" if cloud_ready else "BLOCKED"},
            "model": model,
            "voice": voice_status,
            "network": {"state": "NOT_PROBED", "reason": "No remote connectivity probe is performed."},
            "billing": {"local_usd": 0, "external_usd": None,
                        "reason": "Local inference is $0 marginal; cloud cost is not measured."},
            "active": state.active,
            "completed_turns": state.turns,
            "telemetry": (
                _public(state.telemetry.status) if state.telemetry is not None else {
                    "enabled": False,
                    "reason": state.telemetry_error or "Local telemetry has not been initialized.",
                }
            ),
        }

    @asynccontextmanager
    async def lifespan(app):
        from field_agent.clients import ConfigurationError

        from .telemetry import configure_local_telemetry

        try:
            if native_runtime is not None:
                await _resolve(native_runtime.startup())
            try:
                state.telemetry = (telemetry_factory or configure_local_telemetry)()
            except ConfigurationError:
                state.telemetry_error = "Local telemetry startup failed; verify explicit configuration."
            yield
        finally:
            for task in tuple(state.tasks):
                task.cancel()
            if state.tasks:
                await asyncio.gather(*state.tasks, return_exceptions=True)
            try:
                if state.cloud is not None:
                    await _resolve(state.cloud.close())
            finally:
                try:
                    if state.telemetry is not None:
                        await state.telemetry.aclose()
                finally:
                    if native_runtime is not None:
                        await _resolve(native_runtime.aclose())
                    else:
                        try:
                            await _resolve(voice.close())
                        finally:
                            try:
                                if floor_voice_adapter is not None:
                                    await _resolve(floor_voice_adapter.close())
                            finally:
                                if model_controller is not None:
                                    await _resolve(model_controller.stop())

    app = FastAPI(title="Contoso FieldConsole", docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.add_middleware(LoopbackPolicy)
    app.state.console = state

    async def body(request):
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ValueError("Same-origin application/json required.")
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > 20_000:
                raise ValueError("Request exceeds the local turn limit.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("A JSON object is required.")
        return data

    def error(message, status=409):
        return JSONResponse({"error": message}, status_code=status)

    class OwnedSSE(Response):
        media_type = "text/event-stream"

        def __init__(self, work, *, failure="Local request failed. Verify runtime prerequisites."):
            super().__init__(content=None, media_type=self.media_type)
            self.work = work
            self.failure = failure
            self.raw_headers = [(b"content-type", b"text/event-stream; charset=utf-8")]

        async def __call__(self, scope, receive, send):
            events: asyncio.Queue = asyncio.Queue(maxsize=32)
            sentinel = object()

            async def emit(event):
                await events.put(_public(event))

            async def producer():
                try:
                    async with asyncio.timeout(120):
                        await self.work(emit)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - SDK diagnostics may contain credentials.
                    await emit({"type": "error", "message": self.failure})
                finally:
                    if not asyncio.current_task().cancelling():
                        await events.put(sentinel)

            async def disconnected():
                while True:
                    if (await receive())["type"] == "http.disconnect":
                        return

            async def write():
                await send({"type": "http.response.start", "status": 200,
                            "headers": self.raw_headers})
                while True:
                    try:
                        event = await asyncio.wait_for(events.get(), timeout=10)
                    except TimeoutError:
                        payload = b": keepalive\n\n"
                    else:
                        if event is sentinel:
                            break
                        encoded = json.dumps(event, ensure_ascii=False, allow_nan=False)
                        if len(encoded.encode("utf-8")) > 96_000:
                            raise ValueError("Event exceeds the stream limit.")
                        payload = f"data: {encoded}\n\n".encode()
                    await send({"type": "http.response.body", "body": payload, "more_body": True})
                await send({"type": "http.response.body", "body": b"", "more_body": False})

            owner = asyncio.create_task(producer())
            disconnect = asyncio.create_task(disconnected())
            writer = asyncio.create_task(write())
            tasks = {owner, disconnect, writer}
            state.tasks.update(tasks)
            try:
                await asyncio.wait({writer, disconnect}, return_when=asyncio.FIRST_COMPLETED)
                if writer.done():
                    await writer
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                state.tasks.difference_update(tasks)
                state.active = None

    @asynccontextmanager
    async def local_updates(prompt):
        turn = state.telemetry.turn(state.session_id) if state.telemetry is not None else nullcontext()
        with turn:
            async with factory() as agent, agent.run(prompt, stream=True) as updates:
                yield updates

    async def run_turn(prompt, emit):
        from agent_framework import AgentResponse, AgentResponseUpdate, Content

        text = ""
        preview = []
        calls = {}
        citations = {}
        await emit({"type": "started", "runtime": "LOCAL"})
        # The same producer task owns MCP entry, streaming and async context teardown.
        async with local_updates(prompt) as updates:
            async for update in updates:
                contents = getattr(update, "contents", ()) or ()
                # Preserve SDK occurrence/replace semantics, not repeated response envelopes.
                preview.append(AgentResponseUpdate(
                    contents=[Content.from_dict(content.to_dict()) for content in contents],
                    role=getattr(update, "role", None),
                    author_name=getattr(update, "author_name", None),
                    message_id=getattr(update, "message_id", None),
                    merge_mode=getattr(update, "merge_mode", None),
                ))
                if (
                    getattr(update, "merge_mode", None) == "replace"
                    or any(content.type == "text" for content in contents)
                ):
                    current = AgentResponse.from_updates(deepcopy(preview)).text
                    changed = current != text
                    text = current
                    if len(text) > 24_000:
                        raise ValueError("Model answer exceeded the local turn limit.")
                    if changed:
                        await emit({"type": "delta", "text": text})
                for content in contents:
                    kind = getattr(content, "type", None)
                    call_id = getattr(content, "call_id", None)
                    if kind == "function_call" and call_id:
                        if call_id not in calls:
                            if len(calls) >= 64:
                                raise ValueError("Tool timeline exceeded its limit.")
                            calls[call_id] = {"name": content.name, "started": time.monotonic()}
                            await emit({"type": "tool", "call_id": call_id, "tool": content.name,
                                        "state": "running", "runtime": "LOCAL",
                                        "latency_ms": None, "tokens": None})
                    elif kind == "function_result" and call_id in calls:
                        call = calls[call_id]
                        result = getattr(content, "result", None)
                        failed = bool(getattr(content, "exception", None))
                        await emit({
                            "type": "tool", "call_id": call_id, "tool": call["name"],
                            "state": "failed" if failed else "complete", "runtime": "LOCAL",
                            "latency_ms": round((time.monotonic() - call["started"]) * 1000, 1),
                            "tokens": None,
                            "result": "Tool failed." if failed else _public(result),
                        })
                        if call["name"] == "search_manuals" and not failed:
                            try:
                                parsed = json.loads(result) if isinstance(result, str) else result
                                items = parsed.get("items", []) if not (
                                    parsed.get("isError") or parsed.get("error")
                                ) else []
                                for item in items[:16]:
                                    if all(isinstance(item.get(k), str)
                                           and item[k].strip()
                                           for k in ("manual", "section", "text")) and re.fullmatch(
                                               r"[0-9]+\.[0-9]+", item["section"],
                                           ):
                                        key = (item["manual"], item["section"])
                                        citations[key] = {k: item.get(k, "")
                                                          for k in ("manual", "section", "title", "text")}
                            except (ValueError, TypeError, AttributeError):
                                pass
                            await emit({"type": "citations", "items": list(citations.values())})
                    elif kind == "usage":
                        usage = getattr(content, "usage_details", None)
                        if usage is not None:
                            await emit({"type": "usage", "tokens": _public(usage)})
            response = await updates.get_final_response()
            text = response.text
            if not isinstance(text, str) or len(text) > 24_000:
                raise ValueError("Model answer exceeded the local turn limit.")
        state.turns += 1
        section_index = {}
        for manual, section in citations:
            section_index.setdefault(manual, set()).add(section)
        await emit({
            "type": "answer", "text": text, "citations": list(citations.values()),
            **citation_envelope(text, section_index),
        })
        await emit({"type": "done"})

    async def run_cloud_turn(prompt, emit):
        from field_console.cloud import ConsoleCloud, ConsoleCloudError

        try:
            if state.cloud is None:
                state.cloud = (cloud_factory or ConsoleCloud)()
            async with aclosing(state.cloud.stream(prompt)) as updates:
                async for update in updates:
                    if update.get("type") == "answer":
                        state.cloud_model = update.get("model")
                    elif update.get("type") == "usage":
                        state.cloud_usage = update.get("tokens")
                    elif update.get("type") == "done":
                        state.turns += 1
                    await emit(update)
        except ConsoleCloudError as exc:
            await emit({"type": "error", "message": str(exc)})

    async def floor_readiness():
        from .floor_view import public_status

        try:
            observed = await _resolve(floor_status()) if floor_status is not None else {}
            result = public_status(observed, _public)
        except Exception:  # noqa: BLE001 - callback diagnostics must remain private.
            result = public_status({}, _public)
            result["reason"] = "Floor status cannot be verified."
        if floor_runner is None:
            result.update(readiness="BLOCKED", reason="No local floor runner is configured.")
        result["active"] = state.active
        if floor_voice_adapter is not None:
            try:
                available = await _resolve(floor_voice_adapter.availability())
                if not isinstance(available, dict):
                    raise TypeError("Speech availability must be a mapping.")
            except Exception:  # noqa: BLE001 - optional speech failure must not disable verified typed floor requests.
                available = {"ready": False, "reason": "Speech readiness cannot be verified; typed questions remain available."}
            result["voice"] = _public({"enabled": True, "ready": available.get("ready") is True,
                "reason": available.get("reason", ""), "model": available.get("model"),
                "provider": available.get("provider"), "mode": "record_then_transcribe",
                "alias": available.get("alias"),
                "capture_active": available.get("capture_active") is True})
        return result

    @app.get("/floor")
    async def floor_index():
        return FileResponse(STATIC / "floor.html", media_type="text/html")

    @app.get("/api/floor/status")
    async def floor_status_route():
        return JSONResponse(await floor_readiness())

    @app.post("/api/floor/chat")
    async def floor_chat(request: Request):
        from .floor_view import stream_turn

        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON floor request.", 400)
        question = data.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 8_000:
            return error("Enter a question of at most 8,000 characters.", 400)
        speech_id = data.get("voice_transcript_id")
        if speech_id is not None:
            from .voice import VoiceUnavailable

            if floor_voice_adapter is None:
                return error("Floor speech input is disabled.", 409)
            try:
                floor_previews.validate(speech_id, question)
            except VoiceUnavailable as failure:
                return error(str(failure), 409)
        ready = await floor_readiness()
        if ready["readiness"] != "READY":
            return error(ready["reason"] or "Local floor readiness is unverified.")
        if not state.claim("floor"):
            return error("A capture, chat or model operation is already active.")
        if speech_id is not None:
            try:
                question = floor_previews.validate(speech_id, question, consume=True)
                if floor_voice_observer is not None:
                    floor_voice_observer({"event": "speech_submitted", "voice_transcript_id": speech_id, "question": question})
            except VoiceUnavailable as failure:
                state.active = None
                return error(str(failure), 409)
            except OSError:
                state.active = None
                return error("Speech submission evidence could not be saved; no agent request started. Recapture or use a typed question.", 409)
        else:
            question = question.strip()
        return OwnedSSE(
            lambda emit: stream_turn(floor_runner, question, emit, _public, capture=floor_capture),
            failure="Local floor request stopped without a verified answer. No fallback was attempted.",
        )

    @app.post("/api/floor/voice/capture")
    async def floor_voice_capture(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON speech request.", 400)
        if data.get("explicit_action") is not True:
            return error("Speech capture requires an explicit push-to-talk action.", 400)
        if floor_voice_adapter is None:
            return error("Floor speech input is disabled.")
        ready = await floor_readiness()
        if ready["readiness"] != "READY" or ready["voice"]["ready"] is not True:
            return error(ready["reason"] or ready["voice"].get("reason", "Speech or floor readiness is unverified."))
        if not state.claim("floor_capture"):
            return error("A capture, chat or model operation is already active.")

        async def capture_floor(emit):
            final = False
            try:
                async with aclosing(floor_voice_adapter.stream_capture(explicit_action=True)) as updates:
                    async for event in updates:
                        if event.get("type") == "final_transcript":
                            if final:
                                raise ValueError("Speech returned multiple final transcripts.")
                            identity = floor_previews.issue(event.get("text"))
                            event = {**event, "voice_transcript_id": identity}
                            if floor_voice_observer is not None:
                                floor_voice_observer({"event": "speech_preview", **event})
                            final = True
                        await emit(event)
                if not final:
                    await emit({"type": "error", "message": "No final speech was recognized. Nothing was sent to the agent."})
                else:
                    await emit({"type": "done"})
            finally:
                await _resolve(floor_voice_adapter.stop(cancel=True))

        return OwnedSSE(capture_floor, failure="Local speech capture failed. Verify microphone permission/input device and the speech worker. No transcript or cloud recognizer was substituted.")

    @app.post("/api/floor/voice/stop")
    async def floor_voice_stop(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON speech stop request.", 400)
        if floor_voice_adapter is None or state.active != "floor_capture":
            return error("No owned floor microphone capture is active.")
        await _resolve(floor_voice_adapter.stop(cancel=data.get("cancel") is True))
        return JSONResponse({"state": "stopping"})

    @app.get("/")
    async def index():
        return RedirectResponse("/floor", status_code=307)

    @app.get("/static/{name}")
    async def asset(name: str):
        if name not in {"floor.css", "floor.js"}:
            return error("Asset not found.", 404)
        return FileResponse(STATIC / name)

    @app.get("/api/status")
    async def status():
        return JSONResponse(await readiness())

    @app.get("/api/outbox")
    async def outbox():
        try:
            items = await _resolve(reader())
            if not isinstance(items, list):
                raise TypeError("Invalid persisted outbox result.")
            return JSONResponse({"state": "PERSISTED" if items else "EMPTY",
                                 "items": _public(items[:100]), "total": len(items),
                                 "reason": "No persisted items." if not items else "",
                                 "readonly": True})
        except FileNotFoundError:
            return JSONResponse({"state": "MISSING", "items": [], "readonly": True,
                                 "reason": "Outbox database or table is missing; queue persistence is unverified."})
        except sqlite3.OperationalError as exc:
            missing = "no such table: outbox" in str(exc)
            return JSONResponse({
                "state": "MISSING" if missing else "UNAVAILABLE", "items": [], "readonly": True,
                "reason": ("Outbox table is missing; queue persistence is unverified."
                           if missing else "The persisted outbox could not be read."),
            })
        except Exception:  # noqa: BLE001 - reader diagnostics are not a public response.
            return JSONResponse({"state": "UNAVAILABLE", "items": [], "readonly": True,
                                 "reason": "The persisted outbox could not be read."})

    @app.post("/api/chat")
    async def chat(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON chat request.", 400)
        mode = data.get("mode", "LOCAL")
        if not isinstance(mode, str) or mode not in {"LOCAL", "CLOUD"}:
            return error("Unsupported runtime.", 400)
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8_000:
            return error("Enter a prompt of at most 8,000 characters.", 400)
        if mode == "CLOUD":
            ready, reason = cloud_status()
            if not ready:
                return error(reason)
        else:
            ready = await readiness()
            if not ready["chat_ready"]:
                return error(ready["reason"])
        if not state.claim("chat"):
            return error("A capture, chat or model operation is already active.")
        if mode == "CLOUD":
            return OwnedSSE(
                lambda emit: run_cloud_turn(prompt.strip(), emit),
                failure="CLOUD request failed. No local fallback or automatic retry was attempted.",
            )
        return OwnedSSE(lambda emit: run_turn(prompt.strip(), emit))

    @app.post("/api/model/start")
    async def start(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON model request.", 400)
        model = data.get("model")
        if not isinstance(model, str) or model not in MODEL_IDS:
            return error("Choose Nano, Lightning or the Foundry Local fallback.", 400)
        if model_controller is None:
            return error("No approved local model controller is configured.")
        status = await model_status()
        targets = status.get("targets", {})
        target = targets.get(model) if isinstance(targets, Mapping) else None
        if (
            not isinstance(target, Mapping)
            or target.get("ready") is not True
            or target.get("blockers")
        ):
            reason = target.get("reason") if isinstance(target, Mapping) else None
            return error(reason or "Target cache and readiness are unverified.")
        if not state.claim("model"):
            return error("Stop the active chat or capture before changing models.")
        try:
            stopped = await _resolve(model_controller.stop())
            if not isinstance(stopped, Mapping) or stopped.get("readiness") != "STOPPED":
                return error("Owned model stop is unverified; the next model was not started.")
            result = await _resolve(model_controller.start(model))
            return JSONResponse(_public(result))
        except Exception:  # noqa: BLE001 - model/provider diagnostics must remain private.
            return error("Local model start failed; no download or cloud fallback was attempted.")
        finally:
            state.active = None

    @app.post("/api/model/stop")
    async def stop_model(request: Request):
        try:
            await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON request.", 400)
        if model_controller is None or not state.claim("model"):
            return error("Model stop is unavailable while another operation is active.")
        try:
            return JSONResponse(_public(await _resolve(model_controller.stop())))
        except Exception:  # noqa: BLE001 - model/provider diagnostics must remain private.
            return error("Owned model stop failed.")
        finally:
            state.active = None

    @app.post("/api/voice/capture")
    async def capture(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON capture request.", 400)
        if data.get("explicit_action") is not True:
            return error("Capture requires an explicit push-to-talk action.", 400)
        ready = await readiness()
        if not ready["chat_ready"] or not ready["voice"].get("ready"):
            return error(ready["reason"] or ready["voice"].get("reason", "Local ASR is unavailable."))
        if not state.claim("capture"):
            return error("A local capture, chat or model operation is already active.")

        async def capture_turn(emit):
            final = ""
            try:
                async with aclosing(voice.stream_capture(explicit_action=True)) as capture_events:
                    async for event in capture_events:
                        await emit(event)
                        if event.get("type") == "final_transcript":
                            final = event.get("text", "")
                if final.strip():
                    state.active = "chat"
                    await run_turn(final, emit)
                else:
                    await emit({"type": "error", "message": "No final speech was recognized."})
            finally:
                await _resolve(voice.stop(cancel=True))

        return OwnedSSE(capture_turn)

    @app.post("/api/voice/stop")
    async def stop_voice(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON stop request.", 400)
        if state.active != "capture":
            return error("No owned microphone capture is active.")
        await _resolve(voice.stop(cancel=data.get("cancel") is True))
        return JSONResponse({"state": "stopping"})

    @app.post("/api/voice/speak")
    async def speak(request: Request):
        try:
            data = await body(request)
        except (ValueError, TypeError):
            return error("Invalid bounded JSON playback request.", 400)
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 16_000:
            return error("Spoken text is empty or exceeds the local turn limit.", 400)
        available = await _resolve(voice.availability())
        if not available.get("playback_ready"):
            return error("Local spoken playback is blocked; verify human approval and dependencies.")
        if data.get("explicit_action") is not True or not state.claim("playback"):
            return error("Explicit playback is required and another operation must not be active.")

        async def playback(emit):
            try:
                await voice.speak(text, explicit_action=True)
                await emit({"type": "playback_done"})
            finally:
                await _resolve(voice.stop(cancel=True))

        return OwnedSSE(playback)

    return app


def serve(
    app=None, *, run_factory=None, model_controller=None, voice_adapter=None, native_runtime=None,
) -> None:
    """No host/port overrides: this unauthenticated console is loopback-only."""
    import uvicorn

    if app is None:
        if model_controller is None and native_runtime is None:
            from .model_manager import LocalModelController

            model_controller = LocalModelController()
        app = build_app(
            run_factory, model_controller, voice_adapter, native_runtime=native_runtime,
        )
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=False, access_log=False)


def main(
    port: int = PORT, *, native_config: Path | None = None, run_native=False,
    allow_microphone=False, allow_playback=False, confirm_native_offline=False, native_manager=None,
) -> int:
    if type(port) is not int or port != PORT:
        raise ValueError("FieldConsole is restricted to 127.0.0.1:8765.")
    if any((
        run_native, allow_microphone, allow_playback, confirm_native_offline,
        native_manager is not None,
    )) and native_config is None:
        raise ValueError("Explicit native configuration is required for native operation approvals.")
    if native_config is not None:
        from .native import NativeRuntimeConfig, create_native_runtime

        native = create_native_runtime(
            NativeRuntimeConfig.from_file(native_config), manager=native_manager,
            attach_approved=run_native, model_load_approved=run_native,
            initialize_approved=run_native,
            service_start_approved=run_native, capture_approved=allow_microphone,
            playback_approved=allow_playback, offline_confirmed=confirm_native_offline,
        )
        serve(native_runtime=native)
    else:
        serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
