"""Opt-in frozen-set comparison. Check-only never starts a model or scores a row."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import traceback
from copy import deepcopy
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from scripts.floor_qualification import (
    MODEL,
    PROJECT,
    append,
    environment,
    fresh_directory,
    joined_thread,
    now,
    resolve_environment_file,
)


def write(path, value):
    from scripts.floor_proof import write as write_json

    write_json(path, value)


def read(path):
    return json.loads(path.read_text("utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def configuration(snapshot):
    config = read(ROOT / "eval.yaml")
    questions = (ROOT / config["dataset"]["local_uri"]).resolve()
    frozen = read(snapshot / "evaluation-freeze.json")
    pins = config["comparison"]
    if digest(questions) != pins["questions_sha256"] or digest(questions.parent / "expectations.json") != pins["predictions_sha256"]:
        raise ValueError("Frozen questions or original predictions changed; no execution permitted.")
    for name, expected in frozen["snapshot_hashes"].items():
        if digest(snapshot / name) != expected:
            raise ValueError("Frozen snapshot hash mismatch: " + name)
    cases = [json.loads(line) for line in questions.read_text("utf-8").splitlines()]
    if len(cases) != 15 or len({case["id"] for case in cases}) != 15:
        raise ValueError("Exactly the 15 unique frozen cases are required.")
    definitions = []
    for evaluator in config["evaluators"]:
        definition = evaluator
        if (definition["name"], definition["version"]) != (evaluator["name"], evaluator["version"]):
            raise ValueError("Cached evaluator identity/version differs from the selected contract.")
        definitions.append(definition)
    return config, cases, definitions


async def toolbox_definitions(endpoint, token):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.types import PaginatedRequestParams

    tools, cursor, seen = [], None, set()
    async with (
        asyncio.timeout(90),
        httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, timeout=30,
                           trust_env=False, follow_redirects=False) as client,
        streamable_http_client(endpoint, http_client=client, terminate_on_close=False) as (incoming, outgoing),
        ClientSession(incoming, outgoing, read_timeout_seconds=30) as session,
    ):
        await session.initialize()
        for _ in range(5):
            page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
            wire = page.model_dump(mode="json", by_alias=True, exclude_none=True)
            if wire.get("error") or wire.get("errors") or wire.get("_meta", {}).get("errors"):
                raise ValueError("Toolbox reported an error; no partial schema accepted.")
            tools.extend(wire["tools"])
            cursor = wire.get("nextCursor")
            if not cursor:
                break
            if cursor in seen:
                raise ValueError("Repeated Toolbox cursor; no partial schema accepted.")
            seen.add(cursor)
        else:
            raise ValueError("Toolbox schema page bound exceeded.")
    if not tools or len({tool["name"] for tool in tools}) != len(tools):
        raise ValueError("Toolbox returned empty or duplicate schemas.")
    return tools


def project_client(endpoint):
    from azure.ai.projects import AIProjectClient
    from azure.core.pipeline.transport import RequestsTransport
    from azure.identity import AzureCliCredential

    credential = AzureCliCredential(process_timeout=15)
    client = AIProjectClient(endpoint=endpoint, credential=credential, allow_preview=True,
                            transport=RequestsTransport(use_env_settings=False), retry_total=0,
                            connection_timeout=15, read_timeout=60, logging_enable=False)
    return credential, client


def preflight(args, directory):
    from field_console.model_metadata import definition_model
    from scripts.floor_observability import project_endpoint

    config, cases, definitions = configuration(args.snapshot)
    environment_file = resolve_environment_file(args.project_env_file)
    endpoint = project_endpoint(environment_file)
    credential, client = project_client(endpoint)
    with credential, client:
        deployment = next((row.as_dict() for row in client.deployments.list()
                           if row.name == config["options"]["eval_model"]), None)
        if deployment is None or deployment.get("capabilities", {}).get("chat_completion") != "true":
            raise ValueError("The requested existing judge deployment is unavailable; parked for the presenter. Nothing was deployed.")
        agent = client.agents.get(config["agent"]["name"]).as_dict()
        model = definition_model(agent, config["agent"]["name"])
        if not model.get("model") or not model.get("agent_version"):
            raise ValueError("Existing hosted model/version could not be verified.")
        toolbox = agent["versions"]["latest"]["definition"]["environment_variables"]["TOOLBOX_ENDPOINT"]
        target, project = urlsplit(toolbox), urlsplit(endpoint)
        if (target.scheme != "https" or target.netloc != project.netloc or
                not target.path.startswith(project.path.rstrip("/") + "/toolboxes/") or
                not target.path.endswith("/mcp") or target.fragment or target.username):
            raise ValueError("Live Toolbox is outside the registered project; no credential sent.")
        token = credential.get_token("https://ai.azure.com/.default")
        tools = asyncio.run(toolbox_definitions(toolbox, token.token))
        with client.get_openai_client(max_retries=0, timeout=60) as openai:
            existing = [{"id": row.id, "name": row.name} for row in openai.evals.list(limit=5)]
    runtime_files = [ROOT / name for name in (
        "src\\field_agent\\floor_agent.py", "src\\field_console\\cloud.py",
        "src\\local_runtime\\floor_sections.py", "src\\local_runtime\\floor_relevance.py",
        "src\\local_runtime\\floor_cloud_view.py", "src\\local_runtime\\floor_routing.py",
        "src\\local_runtime\\floor_view.py", "src\\local_runtime\\static\\floor.js",
        "src\\local_runtime\\floor_evaluation.py", "scripts\\floor_evaluation.py", "eval.yaml",
    )]
    result = {"at": now(), "scope": "Frozen read-only quality comparison, not physical-offline qualification.",
              "environment_file": str(environment_file), "project_endpoint": endpoint,
              "agent": config["agent"]["name"], "hosted": model, "judge": deployment,
              "question_count": len(cases), "questions_sha256": config["comparison"]["questions_sha256"],
              "predictions_sha256": config["comparison"]["predictions_sha256"],
              "sdk_root": str(args.sdk_root.resolve()), "snapshot": str(args.snapshot.resolve()),
              "source_pins": {str(path.relative_to(ROOT)): digest(path) for path in runtime_files},
              "cached_evaluators": [{"name": item["name"], "version": item["version"]} for item in definitions],
              "existing_evaluations": existing, "toolbox_tools": tools,
              "contract": config, "runtime_invocations": 0, "scored_runs": 0}
    write(directory / "preflight.json", result)
    print(json.dumps({"state": "preflight_passed", "directory": str(directory),
                      "judge": deployment["name"], "case_count": len(cases),
                      "toolbox_tool_count": len(tools), "model_started": False, "scored_runs": 0}), flush=True)
    return result


def verify_pins(prepared):
    for name, expected in prepared["source_pins"].items():
        if digest(ROOT / name) != expected:
            raise ValueError("Pinned implementation changed; this cohort cannot be silently resumed: " + name)


def capture_complete(http_status, events, dom):
    return (http_status == 200 and any(event.get("type") == "done" for event in events)
            and not any(event.get("type") == "error" for event in events)
            and dom["turn_state"] == "done" and not dom["javascript_errors"])


def browser_capture(directory, runtime, cases, cloud_events):
    from playwright.sync_api import sync_playwright

    from local_runtime.floor_evaluation import cloud_interaction, code_checks, native_interaction

    rows = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 1000})
            page.set_default_timeout(180_000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://127.0.0.1:8765/floor")
            page.wait_for_load_state("networkidle")
            for index, case in enumerate(cases, 1):
                page.locator("#floor-send").wait_for(state="visible")
                from playwright.sync_api import expect

                expect(page.locator("#floor-send")).to_be_enabled()
                page.locator("#floor-question").fill(case["query"])
                began = time.monotonic()
                with page.expect_response("**/api/floor/chat") as pending:
                    page.locator("#floor-send").click()
                response = pending.value
                body = response.body().decode("utf-8")
                expect(page.locator("#floor-answer")).to_have_attribute("aria-busy", "false")
                elapsed = time.monotonic() - began
                events = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
                text = page.locator("#floor-answer").inner_text()
                dom = {"answer": text, "html": page.locator("#floor-answer").inner_html(),
                       "turn_state": page.locator("#floor-turn-state").get_attribute("data-state"),
                       "origin": page.locator("#floor-answer-origin").text_content(),
                       "sources": page.locator("#floor-answer .source").all_text_contents(),
                       "javascript_errors": list(errors)}
                write(directory / f"{case['id']}-dom.json", dom)
                write(directory / f"{case['id']}-sse.json", {"http_status": response.status, "events": events})
                page.screenshot(path=str(directory / f"{case['id']}.png"), full_page=True)
                complete = capture_complete(response.status, events, dom)
                reported = [event.get("runtime") for event in events
                            if event.get("type") in {"answer", "verified_answer"} and event.get("runtime")]
                if runtime == "cloud" and reported and reported[-1] != "CLOUD":
                    write(directory / f"{case['id']}-wrong-origin.json", {"expected": "CLOUD", "observed": reported[-1]})
                    raise RuntimeError("Observed answer origin changed; no local answer will be submitted as cloud.")
                if runtime == "laptop":
                    raw = read(directory / f"floor-turn-{index}.json")
                    interaction, calls, definitions = native_interaction(raw, text)
                    actual_calls, model = raw["calls"], raw["model"]
                    model_source = "owned_sdk_health_and_native_request"
                else:
                    updates = deepcopy(cloud_events.get(case["query"], []))
                    write(directory / f"{case['id']}-sdk-updates.json", updates)
                    interaction, calls = cloud_interaction(updates, text)
                    tools = read(directory.parent / "preflight.json")["toolbox_tools"]
                    definitions = [{"type": "function", "function": {"name": tool["name"],
                                   "description": tool.get("description", ""),
                                   "parameters": tool["inputSchema"]}} for tool in tools]
                    actual_calls = [{"name": event["tool"], "arguments": event.get("arguments"),
                                     "result": event.get("result")} for event in updates
                                    if event.get("type") == "tool" and event.get("state") in {"complete", "failed"}]
                    model = next((event.get("model") for event in reversed(updates) if event.get("type") == "answer"), None)
                    model_source = next((event.get("model_source") for event in reversed(updates) if event.get("type") == "answer"), None)
                row = {"id": runtime + ":" + case["id"], "runtime": runtime, "case_id": case["id"],
                       "query": case["query"], "response": text, "complete": complete,
                       "model": model, "model_source": model_source, "latency_seconds": elapsed, "calls": actual_calls,
                       "citations": dom["sources"], "interaction": interaction, "tool_calls": calls,
                       "tool_definitions": definitions,
                       "context": json.dumps([call.get("result") for call in actual_calls], ensure_ascii=False)}
                row["code_checks"] = code_checks(case, row)
                append(directory / "captured-rows.jsonl", row)
                rows.append(row)
                print(json.dumps({"runtime": runtime, "case": case["id"], "complete": complete,
                                  "calls": len(calls), "seconds": round(elapsed, 3)}), flush=True)
        finally:
            browser.close()
    return rows


async def capture(directory):
    import uvicorn

    from field_console.cloud import ConsoleCloud
    from local_runtime.floor_transport import ObservedIngestionTransport
    from local_runtime.telemetry import configure_local_telemetry
    from local_runtime.telemetry_storage import prepare_telemetry_storage, write_telemetry_location
    from scripts.floor_console import maintain_delivery, make_app, stop_delivery
    from scripts.floor_observability import connection_string_in_memory, load_probe_host
    from scripts.floor_proof import OwnedServer

    prepared = read(directory / "preflight.json")
    verify_pins(prepared)
    _config, cases, _ = configuration(Path(prepared["snapshot"]))
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", 8765)) == 0:
            raise RuntimeError("Port 8765 is already owned; existing console was not stopped or replaced.")
    local_directory = directory / "laptop"
    local_directory.mkdir(exist_ok=False)
    server = OwnedServer(Path(prepared["sdk_root"]), local_directory, MODEL)
    telemetry = delivery_task = None
    stop = asyncio.Event()
    cloud_events = {}

    class RecordedCloud(ConsoleCloud):
        async def prepare(self):
            await super().prepare()
            if self._definition_info["agent_version"] != prepared["hosted"]["agent_version"]:
                raise RuntimeError("Hosted agent version changed after preflight; no substitute version was invoked.")

        async def stream(self, prompt):
            updates = cloud_events.setdefault(prompt, [])
            async for event in super().stream(prompt):
                updates.append(deepcopy(event))
                yield event

    storage = prepare_telemetry_storage(PROJECT)
    write_telemetry_location(directory, storage)
    try:
        ready = await joined_thread(server.start, cancel=server.done.set)
        env_file = Path(prepared["environment_file"])
        ingestion_host = load_probe_host(None, env_file)
        connection = connection_string_in_memory(env_file)
        private = (connection, *[item.split("=", 1)[1] for item in connection.split(";") if "=" in item])
        transport = ObservedIngestionTransport(directory / "ingestion-http.jsonl", private_values=private)
        with environment({"AZURE_AI_PROJECT_ENDPOINT": prepared["project_endpoint"],
                          "LOCAL_TELEMETRY_ENABLED": "1", "TELEMETRY_DIR": storage["cache_directory"],
                          "LOCAL_TELEMETRY_LEDGER": str(directory / "span-ledger.jsonl")}):
            telemetry = configure_local_telemetry(connection_string=connection, transport=transport)
            delivery_task = asyncio.create_task(maintain_delivery(telemetry, transport, ingestion_host, stop))
            all_rows = []
            for runtime in ("laptop", "cloud"):
                target = directory / runtime
                target.mkdir(exist_ok=runtime == "laptop")
                app = make_app(ready, Path(prepared["snapshot"]), telemetry=telemetry,
                               ingestion_host=ingestion_host, capture_directory=target,
                               summary_enabled=False, delivery_transport=transport,
                               auto_switch=runtime == "cloud", runtime_status=server.observed_status,
                               cloud_factory=lambda: RecordedCloud(correlate_requests=True, retain_history=False))
                web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8765,
                                                    proxy_headers=False, access_log=False, log_level="warning"))
                serving = asyncio.create_task(web.serve())
                try:
                    until = time.monotonic() + 60
                    while not web.started:
                        if serving.done():
                            await serving
                            raise RuntimeError("Evaluation console exited before readiness.")
                        if time.monotonic() > until:
                            raise TimeoutError("Evaluation console readiness timed out.")
                        await asyncio.sleep(0.1)
                    all_rows.extend(await joined_thread(
                        partial(browser_capture, target, runtime, cases, cloud_events)))
                finally:
                    web.should_exit = True
                    await serving
                if server.unsafe:
                    raise RuntimeError("Owned model safety stop: " + ", ".join(server.unsafe))
            write(directory / "captured-dataset.json", all_rows)
            write(directory / "capture-complete.json", {"at": now(), "rows": len(all_rows),
                  "dataset_sha256": digest(directory / "captured-dataset.json"), "source_pins": prepared["source_pins"]})
    finally:
        server.done.set()
        try:
            await stop_delivery(delivery_task, stop)
        finally:
            try:
                cleanup = await joined_thread(server.close)
                write(directory / "cleanup.json", cleanup)
            finally:
                if telemetry is not None:
                    await telemetry.aclose()


def build_testing_criteria(config):
    criteria = []
    for selected in config["evaluators"]:
        name = selected["name"].split(".", 1)[1]
        mapping = {"query": "{{item.query}}", "response": "{{item.response}}"}
        if name in {"task_adherence", "tool_call_accuracy"}:
            mapping["response"] = "{{item.interaction}}"
            mapping["tool_definitions"] = "{{item.tool_definitions}}"
        if name == "tool_call_accuracy":
            mapping["tool_calls"] = "{{item.tool_calls}}"
        if name == "groundedness":
            mapping["context"] = "{{item.context}}"
        init = {"deployment_name": config["options"]["eval_model"]}
        if "threshold" in selected:
            init["threshold"] = selected["threshold"]
        criteria.append({"type": "azure_ai_evaluator", "name": name,
                         "evaluator_name": selected["name"], "evaluator_version": selected["version"],
                         "initialization_parameters": init, "data_mapping": mapping})
    return criteria


def item_fields():
    return {name: {"type": kind} for name, kind in (
        ("id", "string"), ("runtime", "string"), ("case_id", "string"), ("query", "string"),
        ("response", "string"), ("context", "string"), ("interaction", "array"),
        ("tool_calls", "array"), ("tool_definitions", "array"))}


def ensure_evaluation(client, directory, prepared):
    group_file = directory / "eval-created.json"
    if group_file.exists():
        return read(group_file)
    intent = directory / "eval-create-intent.json"
    if intent.exists():
        raise RuntimeError("Evaluation creation outcome is ambiguous; inspect the saved intent before any retry.")
    config, fields = prepared["contract"], item_fields()
    write(intent, {"at": now(), "cohort": directory.name})
    group = client.evals.create(name=config["name"] + " " + directory.name,
        data_source_config={"type": "custom", "item_schema": {"type": "object", "properties": fields,
                            "required": list(fields)}, "include_sample_schema": False},
        testing_criteria=build_testing_criteria(config),
        metadata={"cohort": directory.name, "questions_sha256": prepared["questions_sha256"]}).model_dump(mode="json")
    write(group_file, group)
    return group


def prepare_evaluation(directory):
    prepared = read(directory / "preflight.json")
    verify_pins(prepared)
    credential, project = project_client(prepared["project_endpoint"])
    with credential, project, project.get_openai_client(max_retries=0, timeout=60) as client:
        group = ensure_evaluation(client, directory, prepared)
    print(json.dumps({"state": "evaluation_definition_created", "eval_id": group["id"],
                      "model_started": False, "scored_runs": 0}), flush=True)


def remote_results(directory, timeout_seconds):
    prepared = read(directory / "preflight.json")
    verify_pins(prepared)
    capture_receipt = read(directory / "capture-complete.json")
    if digest(directory / "captured-dataset.json") != capture_receipt["dataset_sha256"]:
        raise ValueError("Captured responses changed; no submission or resume permitted.")
    rows = read(directory / "captured-dataset.json")
    fields = item_fields()
    if all((directory / f"{runtime}-{kind}.json").exists()
           for runtime in ("laptop", "cloud") for kind in ("run-terminal", "output-items")):
        return {runtime: read(directory / f"{runtime}-run-terminal.json") for runtime in ("laptop", "cloud")}
    credential, project = project_client(prepared["project_endpoint"])
    with credential, project, project.get_openai_client(max_retries=0, timeout=60) as client:
        group = ensure_evaluation(client, directory, prepared)
        runs = {}
        for runtime in ("laptop", "cloud"):
            target = directory / f"{runtime}-run-created.json"
            if target.exists():
                runs[runtime] = read(target)
                continue
            intent = directory / f"{runtime}-run-intent.json"
            if intent.exists():
                raise RuntimeError("Run creation outcome is ambiguous; no duplicate run was created: " + runtime)
            content = [{"item": {key: row[key] for key in fields}} for row in rows if row["runtime"] == runtime]
            if len(content) != 15:
                raise ValueError("Exactly 15 precomputed rows are required per runtime.")
            write(intent, {"at": now(), "runtime": runtime, "eval_id": group["id"]})
            runs[runtime] = client.evals.runs.create(group["id"], name=runtime + " frozen15",
                data_source={"type": "jsonl", "source": {"type": "file_content", "content": content}},
                metadata={"runtime": runtime, "cohort": directory.name}).model_dump(mode="json")
            write(target, runs[runtime])
            print(json.dumps({"state": "evaluation_submitted", "runtime": runtime,
                              "eval_id": group["id"], "run_id": runs[runtime]["id"]}), flush=True)
        until = time.monotonic() + timeout_seconds
        terminal = {"completed", "failed", "canceled", "cancelled"}
        previous = {}
        while True:
            for runtime, run in list(runs.items()):
                if run["status"] not in terminal:
                    run = client.evals.runs.retrieve(run["id"], eval_id=group["id"]).model_dump(mode="json")
                    runs[runtime] = run
                if previous.get(runtime) != run["status"]:
                    append(directory / "evaluation-status.jsonl", {"at": now(), "runtime": runtime,
                                                               "run_id": run["id"], "status": run["status"]})
                    print(json.dumps({"runtime": runtime, "status": run["status"]}), flush=True)
                    previous[runtime] = run["status"]
            if all(run["status"] in terminal for run in runs.values()):
                break
            if time.monotonic() > until:
                raise TimeoutError("Evaluation is still running. Resume this directory; do not capture or submit again.")
            time.sleep(15)
        for runtime, run in runs.items():
            target = directory / f"{runtime}-run-terminal.json"
            if not target.exists():
                write(target, run)
            target = directory / f"{runtime}-output-items.json"
            if not target.exists():
                items = [item.model_dump(mode="json") for item in
                         client.evals.runs.output_items.list(run["id"], eval_id=group["id"], limit=100)]
                write(target, items)
    return runs


def add_arguments(parser):
    parser.add_argument("--sdk-root", type=Path, default=PROJECT / ".runtime" / "sdk")
    parser.add_argument("--snapshot", type=Path, default=PROJECT / ".runtime" / "snapshot")
    parser.add_argument("--project-env-file", type=Path)
    parser.add_argument("--evidence-root", type=Path, default=PROJECT / ".runtime" / "evaluations")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--run", action="store_true", help="Capture both unchanged frozen15 passes and submit precomputed answers to Foundry.")
    modes.add_argument("--check-only", action="store_true", help="Read existing judge, schemas and evaluation access only (default); no model or scores.")
    modes.add_argument("--resume", type=Path, help="Download/finish an existing cohort; never rerun answer production.")
    modes.add_argument("--capture", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--wait-seconds", type=int, default=1800)


def execute(args):
    directory = args.resume or args.capture or fresh_directory(args.evidence_root, "floor-evaluation")
    try:
        if args.capture:
            asyncio.run(capture(directory))
            return 0
        if not args.resume:
            preflight(args, directory)
        if not args.run and not args.resume:
            return 0
        if args.run:
            prepare_evaluation(directory)
            command = [sys.executable, "-B", "-m", "scripts.floor_evaluation", "--capture", str(directory)]
            result = subprocess.run(command, cwd=ROOT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                                                         "LOCAL_TELEMETRY_ENABLED": "0"}, check=False)
            if result.returncode:
                raise RuntimeError("Answer capture stopped; raw evidence and owned cleanup are preserved. No evaluation submitted.")
        remote_results(directory, args.wait_seconds)
        from scripts.floor_evaluation_report import report

        report(directory)
        return 0
    except Exception as error:  # noqa: BLE001 - never echo credential-bearing provider bodies.
        diagnostic = {"at": now(), "error_type": type(error).__name__,
                      "http_status": getattr(error, "status_code", None),
                      "request_id": getattr(error, "request_id", None),
                      "frames": [{"file": Path(frame.filename).name, "line": frame.lineno,
                                  "function": frame.name} for frame in traceback.extract_tb(error.__traceback__)[-6:]]}
        if isinstance(error, ExceptionGroup):
            def leaves(group):
                for child in group.exceptions:
                    if isinstance(child, ExceptionGroup):
                        yield from leaves(child)
                    else:
                        yield {"error_type": type(child).__name__,
                               "http_status": getattr(child, "status_code", None),
                               "frames": [{"file": Path(frame.filename).name, "line": frame.lineno,
                                           "function": frame.name} for frame in traceback.extract_tb(child.__traceback__)[-4:]]}
            diagnostic["nested_errors"] = list(leaves(error))
        if isinstance(error, (ValueError, RuntimeError, TimeoutError)):
            diagnostic["detail"] = str(error)
        append(directory / "errors.jsonl", diagnostic)
        print(json.dumps({"state": "incomplete", "directory": str(directory), **diagnostic}), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    raise SystemExit(execute(parser.parse_args()))
