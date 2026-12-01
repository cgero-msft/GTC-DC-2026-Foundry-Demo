"""Bounded, injected floor callbacks; no model, tool or telemetry ownership."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from queue import Empty, Queue
from threading import Lock

from .floor_sections import build_floor_sections


def _summary_text(calls, text, question):
    if not isinstance(text, str) or not text.strip():
        return ""
    from .floor_summary import validate_summary

    return text if validate_summary(calls, text, question).get("valid") is True else ""


def _answer_payload(result, public, *, kind="answer"):
    if not isinstance(result, Mapping):
        raise TypeError("Invalid floor result.")
    lines = result.get("verified_visible_lines")
    lines = [line for line in lines if isinstance(line, str)] if isinstance(lines, list) else []
    answer = result.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        answer = "\n".join(lines)
    if not answer.strip() or len(answer) > 24_000:
        raise ValueError("No bounded verified floor answer was returned.")
    summary = result.get("summary") or {}
    sections = build_floor_sections(result)
    if result.get("runtime") in {"LOCAL", "CLOUD"}:
        sections = {**(sections or {"procedures": [], "parts": [], "stock": [], "notes": []}), "report_missing": True}
    final = public({
        "type": kind, "answer": answer, "verified_visible_lines": lines,
        "sections": sections,
        "summary_text": _summary_text(result.get("calls", []), summary.get("text_shown", ""), result.get("question", "")),
        "mechanics_pass": result.get("mechanics_pass") if type(result.get("mechanics_pass")) is bool else None,
        **({"runtime": result["runtime"],
            "response_model": result.get("response_model") if isinstance(result.get("response_model"), str) else None,
            "response_model_source": result.get("response_model_source"),
            "response_model_reason": result.get("response_model_reason")}
           if result.get("runtime") in {"LOCAL", "CLOUD"} else {}),
        **({"cloud_trace_id": result["cloud_trace_id"]}
           if re.fullmatch(r"[0-9a-f]{32}", str(result.get("cloud_trace_id", ""))) else {}),
    })
    if len(json.dumps(final, ensure_ascii=False).encode("utf-8")) > 95_000:
        final["verified_visible_lines"] = []
    if len(json.dumps(final, ensure_ascii=False).encode("utf-8")) > 95_000:
        final.pop("sections", None)
    if len(json.dumps(final, ensure_ascii=False).encode("utf-8")) > 95_000:
        raise ValueError("Verified answer exceeded the encoded stream limit.")
    return final


def public_status(observed, public):
    observed = observed if isinstance(observed, Mapping) else {}
    network = observed.get("network")
    network = network if isinstance(network, Mapping) else {}
    telemetry = observed.get("telemetry")
    telemetry = telemetry if isinstance(telemetry, Mapping) else {}

    def label(value):
        return public(value) if isinstance(value, str) else None

    verified = network.get("verified") is True and network.get("state") in {"OFFLINE", "ONLINE"}
    result = {
        "readiness": observed.get("readiness") if observed.get("readiness") in (
            "READY", "BLOCKED", "UNKNOWN",
        ) else "UNKNOWN",
        "reason": label(observed.get("reason")) or "",
        **({"local_warning": label(observed["local_warning"])} if observed.get("local_warning") else {}),
        "model": label(observed.get("model")),
        "provider": label(observed.get("provider")),
        "network": {
            "state": network["state"] if verified else "UNKNOWN",
            "verified": verified,
            "reason": label(network.get("reason")) or (
                "Network state supplied by the floor status callback." if verified
                else "No verified network observation was supplied."
            ),
        },
        "telemetry": {
            **{
                key: value if type(value := telemetry.get(key)) is int and value >= 0 else None
                for key in ("recorded_spans", "stored_spans", "sent_spans", "pending_spans")
            },
            "reason": label(telemetry.get("reason")) or "Trace delivery has not been verified.",
            **({"count_scope": "local_agent_records"} if telemetry.get("count_scope") == "local_agent_records" else {}),
        },
    }
    if observed.get("auto_switch") is True:
        result.update(auto_switch=True,
                      runtime=observed.get("runtime") if observed.get("runtime") in {"LOCAL", "CLOUD"} else "UNKNOWN")
    return result


async def stream_turn(runner, question, emit, public, capture=None):
    """Relay sync callbacks without blocking them, including callbacks from SDK threads."""
    from .floor_routing import FloorRoutingError

    loop = asyncio.get_running_loop()
    began = loop.time()
    pending = Queue(maxsize=64)
    wake = asyncio.Event()
    lock = Lock()
    accepting = True
    finished = False
    incomplete = False
    sequence = 0
    open_tools = []
    completed_calls = []
    verified_streamed = False

    def project(event):
        nonlocal sequence, verified_streamed
        if not isinstance(event, Mapping):
            raise TypeError("Invalid floor event.")
        kind = event.get("event", event.get("type"))
        if kind == "model":
            model = event.get("model")
            index = event.get("request_index")
            return {"type": "model", "model": model if isinstance(model, str) else None,
                    "request_index": index if type(index) is int and index >= 0 else None}
        if kind == "error":
            return {"type": "warning", "message": (
                "A floor callback reported an error. Returned verified lines remain visible."
            )}
        if kind == "verified_answer":
            from .floor_relevance import verified_lines

            expected = verified_lines(completed_calls, question)
            if (not expected or event.get("verified_visible_lines") != expected
                    or event.get("answer") != "\n".join(expected) or event.get("mechanics_pass") is not True):
                raise ValueError("Early verified answer does not match this turn's observed tool results.")
            verified_streamed = True
            return _answer_payload({**event, "calls": completed_calls, "question": question}, public,
                                   kind="verified_answer")
        if kind == "summary_delta" and verified_streamed:
            text = _summary_text(completed_calls, event.get("text"), question)
            return {"type": "summary_delta", "text": text} if text else {"type": "summary_dropped"}
        if kind == "summary_complete" and verified_streamed:
            return {"type": "summary_complete", "text": _summary_text(completed_calls, event.get("text"), question)}
        if kind == "summary_dropped":
            return {"type": "summary_dropped"}
        if kind not in {"tool_start", "tool_result"}:
            return None
        name = event.get("name")
        name = name if isinstance(name, str) else "Unreported tool"
        if kind == "tool_result":
            completed_calls.append({"name": name, "arguments": event.get("arguments"), "result": event.get("result")})
        match = next((tool for tool in open_tools if tool[0] == name), None)
        start_observed = kind == "tool_start" or match is not None
        if kind == "tool_result" and match is not None:
            open_tools.remove(match)
            identifier = match[1]
        else:
            sequence += 1
            identifier = f"ui-tool-{sequence}"
            if kind == "tool_start":
                if len(open_tools) >= 64:
                    raise ValueError("Tool timeline exceeded its limit.")
                open_tools.append((name, identifier))
        displayed_result = event.get("result")
        if kind == "tool_result" and getattr(runner, "auto_switch", False):
            from .floor_cloud_view import display_tool_result

            displayed_result = display_tool_result(name, displayed_result)
        return {
            "type": kind, "occurrence_id": identifier, "name": name,
            "start_observed": start_observed,
            **({"arguments": event["arguments"]} if "arguments" in event else {}),
            **({"result": displayed_result} if kind == "tool_result" and "result" in event else {}),
        }

    def on_event(event):
        nonlocal incomplete
        with lock:
            if not accepting:
                return
            try:
                projected = project(event)
                if projected is None:
                    return
                projected = public(projected)
                if len(json.dumps(projected, allow_nan=False).encode("utf-8")) > 80_000:
                    raise ValueError("Floor event exceeded its limit.")
                pending.put_nowait(projected)
                loop.call_soon_threadsafe(wake.set)
            except Exception:  # noqa: BLE001 - a display callback must not discard a valid answer.
                incomplete = True

    async def relay():
        while True:
            await wake.wait()
            wake.clear()
            while True:
                try:
                    event = pending.get_nowait()
                except Empty:
                    break
                await emit(event)
            if finished:
                return

    await emit({"type": "started", "runtime": "AUTO" if getattr(runner, "auto_switch", False) else "LOCAL"})
    relayer = asyncio.create_task(relay())
    try:
        result = await runner(question, on_event)
        with lock:
            accepting = False
        finished = True
        wake.set()
        await relayer
        if incomplete:
            await emit({"type": "warning", "message": (
                "Some callback details could not be displayed; tool activity may be incomplete."
            )})
        if isinstance(result, Mapping) and result.get("error") is not None:
            if result.get("verified_visible_lines"):
                partial = {**result, "answer": "\n".join(line for line in result["verified_visible_lines"] if isinstance(line, str))}
                await emit(_answer_payload(partial, public, kind="verified_answer"))
            await emit({"type": "error", "message": "The local model request failed. No complete answer was produced; any verified facts shown are partial."})
            return
        original = result
        if isinstance(result, Mapping) and result.get("runtime") == "CLOUD":
            from .floor_cloud_view import hosted_presentation

            result = hosted_presentation(result, completed_calls, question)
        if capture is not None:
            capture(public({"question": question, "raw_result": original,
                            "raw_calls": completed_calls, "presentation": result,
                            "server_seconds": loop.time() - began}))
        await emit(_answer_payload(result, public))
        await emit({"type": "done"})
    except FloorRoutingError as error:
        await emit({"type": "error", "message": str(error)})
    finally:
        with lock:
            accepting = False
        relayer.cancel()
        await asyncio.gather(relayer, return_exceptions=True)
