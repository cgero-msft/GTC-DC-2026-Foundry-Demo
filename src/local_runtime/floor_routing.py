"""Opt-in per-turn routing; never re-ask a dropped cloud turn locally."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import aclosing

LOGGER = logging.getLogger(__name__)


class FloorRoutingError(RuntimeError):
    """Payload-free public routing failure."""


def observed_model(result):
    models = set()
    for row in result.get("raw_responses", []):
        try:
            value = json.loads(row["body"])
        except (KeyError, TypeError, ValueError):
            LOGGER.warning("Native response model metadata could not be decoded.")
            return None
        model = value.get("model") if isinstance(value, dict) else None
        if isinstance(model, str) and model.strip():
            models.add(model)
    return next(iter(models)) if len(models) == 1 else None


class ObservedFloorRouter:
    auto_switch = True

    def __init__(self, local_runner, local_status, *, cloud_factory=None,
                 poll_seconds=2, timeout_seconds=110):
        if cloud_factory is None:
            from field_console.cloud import ConsoleCloud

            cloud_factory = lambda: ConsoleCloud(correlate_requests=True, retain_history=False)
        self._local_runner, self._local_status = local_runner, local_status
        self._factory = cloud_factory
        self._cloud = None
        self._prepared = False
        self._cloud_model = None
        self._poll, self._timeout = poll_seconds, timeout_seconds

    async def prepare(self):
        from opentelemetry.instrumentation.utils import suppress_instrumentation

        # Hosted turns have their own remote traces, not local-agent ledger spans.
        with suppress_instrumentation():
            self._cloud = self._factory()
            try:
                await self._cloud.prepare()
            except BaseException:
                await self._cloud.close()
                self._cloud = None
                raise
        self._prepared = True

    async def close(self):
        if self._cloud is not None:
            cloud, self._cloud = self._cloud, None
            await cloud.close()
        self._prepared = False

    async def status(self):
        value = await self._local_status()
        network = value.get("network", {})
        state = network.get("state") if network.get("verified") is True else "UNKNOWN"
        runtime = {"ONLINE": "CLOUD", "OFFLINE": "LOCAL"}.get(state, "UNKNOWN")
        result = {**value, "auto_switch": True, "runtime": runtime}
        if runtime == "CLOUD":
            result.update(readiness="READY" if self._prepared else "BLOCKED",
                          reason="" if self._prepared else "Cloud preparation is incomplete.",
                          model=self._cloud_model, provider=None)
        elif runtime == "UNKNOWN":
            result.update(readiness="BLOCKED", reason="Connectivity is unverified; no runtime was selected.",
                          model=None, provider=None)
        return result

    async def _cloud_turn(self, question, on_event):
        from opentelemetry.instrumentation.utils import suppress_instrumentation

        answer = None
        with suppress_instrumentation():
            if self._cloud is None:
                await self.prepare()
            async with aclosing(self._cloud.stream(question)) as events:
                async for event in events:
                    kind = event.get("type")
                    if kind == "tool":
                        payload = {"event": "tool_start" if event["state"] == "running" else "tool_result",
                                   "name": event["tool"]}
                        for key in ("arguments", "result"):
                            if key in event:
                                payload[key] = event[key]
                        on_event(payload)
                    elif kind == "answer":
                        model = event.get("model")
                        self._cloud_model = model if isinstance(model, str) and model.strip() else None
                        answer = {"answer": event["text"], "runtime": "CLOUD",
                                  "response_model": self._cloud_model,
                                  "response_model_source": event.get("model_source"),
                                  "response_model_reason": event.get("model_reason"),
                                  "response_id": event.get("response_id"),
                                  "cloud_trace_id": event.get("cloud_trace_id"),
                                  "model": self._cloud_model, "calls": [],
                                  "verified_visible_lines": [], "mechanics_pass": None,
                                  "question": question, "summary": {"enabled": False}}
                    elif kind == "done" and answer is not None:
                        return answer
        raise FloorRoutingError("Cloud stream ended without a complete answer. No local re-ask was made.")

    async def __call__(self, question, on_event):
        state = await self.status()
        if state["readiness"] != "READY":
            raise FloorRoutingError(state["reason"] or "The observed runtime is not ready.")
        if state["runtime"] == "LOCAL":
            result = await self._local_runner(question, on_event)
            model = observed_model(result)
            return {**result, "runtime": "LOCAL", "response_model": model,
                    "response_model_source": "native.response.model" if model else "not_reported"}
        task = asyncio.create_task(self._cloud_turn(question, on_event))
        try:
            async with asyncio.timeout(self._timeout):
                while True:
                    done, _ = await asyncio.wait({task}, timeout=self._poll)
                    if done:
                        return await task
                    current = await self.status()
                    if current["runtime"] != "CLOUD":
                        raise FloorRoutingError("Connection dropped. Cloud turn stopped; no local re-ask was made.")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning("Automatic cloud turn stopped (%s).", type(error).__name__)
            if isinstance(error, FloorRoutingError):
                raise
            raise FloorRoutingError("Cloud turn did not complete. No partial answer or local re-ask was accepted.") from None
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if (task.cancelled() or task.exception() is not None) and self._cloud is not None:
                # The next ONLINE question starts fresh, never retries this one.
                cloud, self._cloud = self._cloud, None
                await cloud.close()
