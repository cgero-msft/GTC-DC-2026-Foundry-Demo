"""Floor UI boundary tests use injected callbacks, never models, tools or cloud."""

import asyncio
import json

import httpx
import pytest

pytest.importorskip("fastapi")

from local_runtime.console import build_app

BASE = "http://127.0.0.1:8765"
HEADERS = {"Origin": BASE}


def ready():
    return {"readiness": "READY", "model": "fixture-local", "provider": "fixture-provider"}


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


async def unused_runner(question, on_event):
    pytest.fail("No inference callback should run.")


def test_floor_page_assets_and_default_unknown_status_do_not_start_runtime():
    app = build_app()

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            index = await client.get("/")
            assert index.status_code == 307 and index.headers["location"] == "/floor"
            page = await client.get("/floor")
            assert page.status_code == 200 and "Contoso Field Console" in page.text
            assert 'href="/static/console.css"' not in page.text
            assert "script-src 'self'" in page.headers["content-security-policy"]
            assert page.headers["cache-control"] == "no-store"
            assert "access-control-allow-origin" not in page.headers
            for name in ("floor.js", "floor.css"):
                assert (await client.get("/static/" + name)).status_code == 200
            for name in ("console.js", "console.css"):
                assert (await client.get("/static/" + name)).status_code == 404
            script = (await client.get("/static/floor.js")).text
            assert "textContent" in script and "innerHTML" not in script
            assert "https://" not in script and "getUserMedia" not in script
            assert (await client.get("/static/floor.html")).status_code == 404
            status = (await client.get("/api/floor/status")).json()
            assert status["readiness"] == "BLOCKED"
            assert status["model"] is None and status["provider"] is None
            assert status["network"]["state"] == "UNKNOWN"
            assert status["network"]["verified"] is False
            assert status["telemetry"]["stored_spans"] is None
            assert status["telemetry"]["sent_spans"] is None
            blocked = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "E42"})
            assert blocked.status_code == 409

    asyncio.run(check())


@pytest.mark.parametrize("headers", [
    {}, {"Origin": "null"}, {"Origin": "http://localhost:8765"},
    {"Origin": BASE, "Sec-Fetch-Site": "cross-site"},
    {"Origin": BASE, "Host": "evil.example:8765"},
])
def test_floor_mutation_uses_existing_origin_policy_before_status_or_runner(headers):
    def uncalled_status():
        pytest.fail("Policy must run before status callbacks.")

    app = build_app(floor_runner=unused_runner, floor_status=uncalled_status)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=headers, json={"question": "E42"})
            assert response.status_code == 403
            assert (await client.get("/floor", headers={"Host": "evil.example:8765"})).status_code == 403

    asyncio.run(check())


@pytest.mark.parametrize("readiness", [None, "BLOCKED", "UNKNOWN"])
def test_floor_unknown_or_guard_blocked_does_not_invoke_runner(readiness):
    app = build_app(floor_runner=unused_runner, floor_status=lambda: {"readiness": readiness})

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "E42"})
            assert response.status_code == 409

    asyncio.run(check())


def test_floor_status_projects_observations_not_invented_counters_and_keeps_errors_private():
    observed = {
        **ready(), "password": "hidden-top-level", "private": "hidden-private-field",
        "network": {"state": "OFFLINE", "verified": False, "reason": "Not observed."},
        "telemetry": {"recorded_spans": 4, "stored_spans": 4, "sent_spans": 0,
                      "pending_spans": 4, "reason": "HTTP 403 ingestion blocked. api_key=hidden-key"},
    }

    async def status_callback():
        return observed

    app = build_app(floor_runner=unused_runner, floor_status=status_callback)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.get("/api/floor/status")
            status = response.json()
            assert status["network"]["state"] == "UNKNOWN"
            assert status["telemetry"]["stored_spans"] == 4
            assert status["telemetry"]["sent_spans"] == 0
            assert "403" in status["telemetry"]["reason"]
            assert "hidden-" not in response.text
            observed["network"]["verified"] = True
            observed["telemetry"]["sent_spans"] = -1
            observed["telemetry"]["stored_spans"] = True
            response = await client.get("/api/floor/status")
            assert response.json()["network"]["state"] == "OFFLINE"
            assert response.json()["telemetry"]["sent_spans"] is None
            assert response.json()["telemetry"]["stored_spans"] is None

        def private_failure():
            raise RuntimeError("Private provider path and AccountKey=hidden-key")

        failed_app = build_app(floor_runner=unused_runner, floor_status=private_failure)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(failed_app), base_url=BASE) as client:
            response = await client.get("/api/floor/status")
            assert response.json()["readiness"] == "UNKNOWN"
            assert "Private provider" not in response.text and "hidden-key" not in response.text

    asyncio.run(check())


def test_floor_stream_orders_actual_tool_occurrences_and_uses_only_final_verified_answer():
    calls = []
    literal = '<img src=x onerror="privateScript()"> P-300 §7.4'

    async def runner(question, on_event):
        calls.append(question)
        on_event({"event": "model", "request_index": 1, "model": "fixture-local"})
        for result in ("First actual result", literal):
            on_event({"event": "tool_start", "name": "search_manuals", "seconds": 0.1,
                      "arguments": {"query": question, "api_key": "hidden-argument"}})
            await asyncio.sleep(0)
            on_event({"event": "tool_result", "name": "search_manuals", "seconds": 0.2,
                      "arguments": {"query": question},
                      "result": {"text": result, "password": "hidden-result"},
                      "native_call_id": "not-a-real-native-id"})
        on_event({"event": "error", "name": "callback", "error": {
            "type": "RuntimeError", "message": "private callback diagnostics",
        }})
        on_event({"event": "answer", "answer": "unsafe callback answer"})
        return {"answer": literal, "verified_visible_lines": [literal], "mechanics_pass": False,
                "raw_model_text": "unsafe private model draft", "calls": [{"secret": "hidden"}]}

    app = build_app(floor_runner=runner, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS,
                                         json={"question": "  E42 fixture  "})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        emitted = events(response)
        assert [event["type"] for event in emitted] == [
            "started", "model", "tool_start", "tool_result", "tool_start", "tool_result",
            "warning", "answer", "done",
        ]
        tools = [event for event in emitted if event["type"].startswith("tool_")]
        assert [event["occurrence_id"] for event in tools] == [
            "ui-tool-1", "ui-tool-1", "ui-tool-2", "ui-tool-2",
        ]
        assert tools[-1]["result"]["text"] == literal
        answer = emitted[-2]
        assert answer["answer"] == literal and answer["verified_visible_lines"] == [literal]
        assert answer["mechanics_pass"] is False
        assert "unsafe" not in response.text and "private callback" not in response.text
        assert "hidden" not in response.text and "native_call_id" not in response.text
        assert calls == ["E42 fixture"]
        assert app.state.console.active is None and not app.state.console.tasks

    asyncio.run(check())


def test_early_verified_sections_match_observed_results_and_bad_summary_is_dropped(monkeypatch):
    import local_runtime.floor_view
    from local_runtime.floor_relevance import verified_lines

    call = {"name": "search_manuals", "arguments": {"query": "fixture"}, "result": {"items": [
        {"manual": "Fixture", "section": "1", "title": "Fixture", "text": "Current tool facts."},
    ]}}
    lines = verified_lines([call], "fixture")
    monkeypatch.setattr(local_runtime.floor_view, "_summary_text", lambda *args: "")

    async def runner(question, on_event):
        on_event({"event": "tool_result", **call})
        payload = {"answer": "\n".join(lines), "verified_visible_lines": lines, "calls": [call],
                   "question": question, "mechanics_pass": True}
        on_event({"event": "verified_answer", **payload})
        await asyncio.sleep(0)
        on_event({"event": "summary_delta", "text": "Unsupported model text."})
        return {**payload, "summary": {"text_shown": "Unsupported model text.", "raw_text": "Private draft"}}

    app = build_app(floor_runner=runner, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "fixture"})
        values = events(response)
        assert [value["type"] for value in values] == ["started", "tool_result", "verified_answer", "summary_dropped", "answer", "done"]
        assert values[2]["answer"] == values[-2]["answer"] == "\n".join(lines)
        assert "Unsupported" not in response.text and "Private draft" not in response.text
        assert not any(value["type"] in {"warning", "error"} for value in values)

    asyncio.run(check())


def test_unbacked_early_callback_does_not_promote_a_model_draft():
    async def runner(question, on_event):
        on_event({"event": "verified_answer", "answer": "Private ungrounded draft", "mechanics_pass": True})
        return {"answer": "Actual final verified line.", "verified_visible_lines": ["Actual final verified line."]}

    app = build_app(floor_runner=runner, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "fixture"})
        values = events(response)
        assert not any(value["type"] == "verified_answer" for value in values)
        assert values[-2]["answer"] == "Actual final verified line."
        assert "Private ungrounded" not in response.text

    asyncio.run(check())


def test_floor_bounded_callback_failures_and_thread_events_do_not_erase_verified_lines():
    async def runner(question, on_event):
        def callbacks():
            on_event(None)
            on_event({"event": "tool_result", "name": "read_fixture", "result": "Observed result"})
            for _ in range(80):
                on_event({"event": "model", "model": "fixture-local"})

        await asyncio.to_thread(callbacks)
        return {"verified_visible_lines": ["Verified fallback line."], "mechanics_pass": False}

    app = build_app(floor_runner=runner, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "E42"})
        emitted = events(response)
        result = next(event for event in emitted if event["type"] == "tool_result")
        assert result["start_observed"] is False and result["result"] == "Observed result"
        assert "arguments" not in result
        assert any(event["type"] == "warning" for event in emitted)
        assert emitted[-2]["answer"] == "Verified fallback line."
        assert emitted[-1]["type"] == "done"
        assert app.state.console.active is None and not app.state.console.tasks

    asyncio.run(check())


def test_floor_runner_exception_is_private_and_request_bounds_precede_callbacks():
    calls = []

    async def fail(question, on_event):
        calls.append(question)
        raise RuntimeError("Private SDK body password=hidden-exception")

    app = build_app(floor_runner=fail, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            for payload in ({}, {"question": " "}, {"question": []}, {"question": "x" * 8001},
                            {"question": "x" * 22000}):
                response = await client.post("/api/floor/chat", headers=HEADERS, json=payload)
                assert response.status_code == 400
            response = await client.post("/api/floor/chat", headers=HEADERS, content="question=E42")
            assert response.status_code == 400 and not calls
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "E42"})
            emitted = events(response)
            assert emitted[-1]["type"] == "error"
            assert not any(event["type"] == "answer" for event in emitted)
            assert "Private SDK" not in response.text and "hidden-exception" not in response.text
            assert app.state.console.active is None and not app.state.console.tasks

    asyncio.run(check())


def test_floor_valid_answer_survives_oversized_duplicate_line_metadata():
    async def runner(question, on_event):
        return {"answer": "Verified answer.", "verified_visible_lines": ["line " * 400] * 100,
                "mechanics_pass": False}

    app = build_app(floor_runner=runner, floor_status=ready)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            response = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "E42"})
        emitted = events(response)
        assert emitted[-2]["answer"] == "Verified answer."
        assert emitted[-2]["verified_visible_lines"] == []
        assert emitted[-1]["type"] == "done"

    asyncio.run(check())


def test_floor_live_events_share_concurrency_and_disconnect_cleanup_with_legacy_console():
    async def check():
        started = asyncio.Event()
        closed = asyncio.Event()
        disconnected = asyncio.Event()
        sent = asyncio.Event()
        owner = []

        async def runner(question, on_event):
            owner.append(asyncio.current_task())
            try:
                on_event({"event": "tool_start", "name": "fixture_tool", "arguments": {}})
                started.set()
                await asyncio.Event().wait()
            finally:
                assert asyncio.current_task() is owner[0]
                closed.set()

        app = build_app(floor_runner=runner, floor_status=ready)
        payload = json.dumps({"question": "E42"}).encode()
        initial = True

        async def receive():
            nonlocal initial
            if initial:
                initial = False
                return {"type": "http.request", "body": payload, "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and b'"type": "tool_start"' in message["body"]:
                sent.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/api/floor/chat",
            "raw_path": b"/api/floor/chat", "query_string": b"", "root_path": "",
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765),
            "headers": [(b"host", b"127.0.0.1:8765"), (b"origin", BASE.encode()),
                        (b"content-type", b"application/json")],
        }
        request = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(sent.wait(), 2)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            blocked = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "Again"})
            assert blocked.status_code == 409
            assert (await client.get("/api/floor/status")).json()["active"] == "floor"
            # Legacy operations still use the same claim, not a second floor-only lock.
            assert app.state.console.claim("chat") is False
            assert app.state.console.claim("model") is False
            assert app.state.console.claim("capture") is False
        disconnected.set()
        await asyncio.wait_for(request, 2)
        assert closed.is_set()
        assert app.state.console.active is None and not app.state.console.tasks
        app.state.console.claim("chat")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=BASE) as client:
            blocked = await client.post("/api/floor/chat", headers=HEADERS, json={"question": "Again"})
            assert blocked.status_code == 409
        app.state.console.active = None

    asyncio.run(check())
