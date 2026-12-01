"""Mirror downloaded Foundry decisions; never rescore, regenerate, or hide rows."""

from __future__ import annotations

import json
import os
from html import escape
from pathlib import Path

from local_runtime.floor_evaluation import aggregate, normalized
from local_runtime.floor_evaluation import result_status as original_result_status
from scripts.floor_evaluation import ROOT, digest, read, write
from scripts.floor_qualification import PROJECT, fresh_directory, now


def result_status(result):
    status = str(result.get("status", "")).casefold()
    if status in {"not_applicable", "skipped"}:
        return "not_applicable"
    if status == "error" or (result.get("sample") or {}).get("error"):
        return "error"
    return original_result_status(result)


def joined_rows(captured, outputs, criteria):
    indexed = {row["id"]: {**row, "results": {}} for row in captured}
    seen = set()
    for runtime, items in outputs.items():
        for item in items:
            source_join = "echoed_capture_identity"
            source = item["datasource_item"]
            source = source.get("item", source.get("input", source))
            if "id" not in source:
                ordinal = item["datasource_item_id"]
                candidates = [row for row in captured if row["runtime"] == runtime]
                if type(ordinal) is not int or not 0 <= ordinal < len(candidates):
                    raise ValueError("Invalid service dataset-row identity.")
                source = candidates[ordinal]
                source_join = "service_datasource_item_id"
            identity = source["id"]
            if identity not in indexed or identity in seen or source["runtime"] != runtime:
                raise ValueError("Unknown, duplicate or wrong-runtime output item; no silent join.")
            seen.add(identity)
            original = indexed[identity]
            if source["query"] != original["query"] or source["response"] != original["response"]:
                raise ValueError("Scored query/answer differs from the captured screen.")
            results = {}
            for result in item["results"]:
                name = result["name"]
                if name in results:
                    raise ValueError("Duplicate criterion decision for one item.")
                results[name] = result
            original["results"] = results
            original["output_item_id"] = item["id"]
            original["output_item_status"] = item["status"]
            original["source_join"] = source_join
    rows = list(indexed.values())
    projection = {"pass": {"passed": True}, "fail": {"passed": False},
                  "not_applicable": {"label": "not_applicable"}, "error": {"error": True}, "missing": {}}
    count_rows = [{"runtime": row["runtime"], "results": {
        name: projection[result_status(value)] for name, value in row["results"].items()}} for row in rows]
    return rows, aggregate(count_rows, criteria)


def disagreements(rows):
    pairs = {}
    for row in rows:
        pairs.setdefault(row["case_id"], {})[row["runtime"]] = row
    output = []
    for identity, pair in pairs.items():
        laptop, cloud = pair["laptop"], pair["cloud"]
        names = set(laptop["results"]) | set(cloud["results"])
        differing_scores = [name for name in sorted(names)
                            if result_status(laptop["results"].get(name, {})) !=
                            result_status(cloud["results"].get(name, {}))]
        if normalized(laptop["response"]) != normalized(cloud["response"]) or differing_scores:
            output.append({"case_id": identity, "answer_text_differs": laptop["response"] != cloud["response"],
                           "criterion_decisions_differ": differing_scores,
                           "laptop": {key: laptop[key] for key in ("response", "results", "code_checks")},
                           "cloud": {key: cloud[key] for key in ("response", "results", "code_checks")}})
    return output


def aggregate_agreement(summary, terminals):
    differences = []
    for runtime, terminal in terminals.items():
        for service in terminal.get("per_testing_criteria_results", []):
            local = next((row for row in summary if row["runtime"] == runtime and
                          row["criterion"] == service.get("name", service.get("testing_criteria"))), None)
            if local is None:
                differences.append({"runtime": runtime, "reason": "Unmatched service aggregate", "service": service})
                continue
            for remote, field in (("passed", "pass"), ("failed", "fail"), ("errored", "error"), ("skipped", "not_applicable")):
                if remote in service and service[remote] != local[field]:
                    differences.append({"runtime": runtime, "criterion": service.get("name", service.get("testing_criteria")),
                                        "field": remote, "service": service[remote], "downloaded_items": local[field]})
    return differences


def evaluation_state(terminals, summary, issues):
    if any(run.get("status") != "completed" for run in terminals.values()):
        return "evaluation_failed"
    if issues:
        return "service_aggregate_mismatch"
    if any(row["error"] or row["missing"] for row in summary):
        return "evaluation_incomplete"
    return "awaiting_human_portal_confirmation"


def bound_portal_confirmation(path, evaluation_id, run_ids):
    if not path.exists():
        return None
    receipt = read(path)
    if (receipt.get("confirmed") is not True or receipt.get("evaluation_id") != evaluation_id
            or receipt.get("run_ids") != run_ids):
        raise ValueError("Human portal confirmation does not bind to these exact evaluation/run IDs.")
    return receipt


def cell(value):
    rate = value["pass_rate"]
    main = f"{value['pass']}/{value['resolved']}" + (f" ({rate:.1%})" if rate is not None else " (not verified)")
    detail = f"{value['fail']} fail; {value['not_applicable']} N/A; {value['error']} errors; {value['missing']} missing"
    return f'<strong>{main}</strong><small>{detail}</small>'


def render(summary, rows, prepared, terminals, issues, differences, review_notes=()):
    edition = ("User-approved evaluator/checker revision 2; same original answers, baseline preserved"
               if prepared.get("approved_revision") else "Frozen read-only evaluation baseline")
    models = {runtime: ", ".join(sorted({row["model"] for row in rows
              if row["runtime"] == runtime and row.get("model")})) or "Model not reported"
              for runtime in ("laptop", "cloud")}
    labels = {item["name"].split(".", 1)[1]: item for item in prepared["contract"]["evaluators"]}
    judge_rows = ""
    for name, selected in labels.items():
        judge_rows += f'<tr><th scope="row">{escape(name.replace("_", " ").capitalize())}<small>Built-in v{escape(selected["version"])}</small></th>'
        for runtime in ("laptop", "cloud"):
            value = next(row for row in summary if row["runtime"] == runtime and row["criterion"] == name)
            judge_rows += f'<td data-runtime="{runtime}" data-criterion="{name}" data-passed="{value["pass"]}" data-resolved="{value["resolved"]}">{cell(value)}</td>'
        judge_rows += "</tr>"
    code_rows = ""
    for criterion in ("facts", "citation"):
        code_rows += '<tr><th scope="row">' + ("Must-include facts" if criterion == "facts" else "Manual citation") + "</th>"
        for runtime in ("laptop", "cloud"):
            values = [row["code_checks"][criterion]["passed"] for row in rows if row["runtime"] == runtime]
            passed, failed = sum(value is True for value in values), sum(value is False for value in values)
            code_rows += f'<td>{passed}/{passed + failed} pass<small>{failed} fail; {sum(value is None for value in values)} N/A or unresolved (see case)</small></td>'
        code_rows += "</tr>"
    links = " ".join(f'<a href="{escape(run["report_url"], quote=True)}">{runtime.capitalize()} in Foundry</a>'
                     for runtime, run in terminals.items() if run.get("report_url"))
    details = ""
    review = "".join("<li>" + escape(note["finding"]) + " " + escape(note.get("proposal", "")) + "</li>"
                     for note in review_notes)
    for row in rows:
        decisions = json.dumps({"built_in": row["results"], "code_checks": row["code_checks"]}, ensure_ascii=False, indent=2)
        details += f'<details><summary>{escape(row["case_id"])} / {row["runtime"]} / {row["latency_seconds"]:.2f}s</summary><p>{escape(row["query"])}</p><pre>{escape(row["response"])}</pre><pre>{escape(decisions)}</pre></details>'
    state = evaluation_state(terminals, summary, issues)
    warning = ("Human portal confirmation pending. No new question or answer was generated to improve these scores."
               if state == "awaiting_human_portal_confirmation" else
               "Partial evaluation: errors remain. The pass rates below cover resolved cases only; no complete Item B or portal qualification is claimed.")
    if state == "awaiting_human_portal_confirmation" and prepared.get("verified_portal_confirmation"):
        warning = "Human confirmed this exact comparison in Foundry. Item B qualified; original answers and baseline remain preserved."
    return '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Contoso Field Agent evaluation comparison</title><style>
:root{font:18px/1.5 "Segoe UI Variable","Segoe UI",Tahoma,sans-serif;color:#1e2d36;background:#eaf0f4}
*{box-sizing:border-box}body{margin:0}header{background:#23465b;color:white;padding:1.2rem max(1rem,calc((100vw - 1200px)/2))}
h1{font-size:1.7rem;margin:0}h2{font-size:1.2rem}p{max-width:76ch}main{max-width:1200px;margin:auto;padding:1rem}
table{width:100%;border-collapse:collapse;background:white;margin:1rem 0 1.5rem;table-layout:fixed}th,td{text-align:left;padding:.8rem;border-bottom:1px solid #c9d6dd;vertical-align:top;overflow-wrap:anywhere}
thead th{background:#315f7c;color:white}th:first-child{width:36%}td strong{font-size:1.35rem;font-variant-numeric:tabular-nums}small{display:block;color:#4a5f6b;font-size:.8rem;margin-top:.25rem}thead small{color:#eaf0f4}
a{color:#315f7c;margin-right:1rem;text-underline-offset:.2em}:focus-visible{outline:4px solid #f6c453;outline-offset:3px}
.notice{border-left:5px solid #f6c453;background:#fff;padding:.7rem 1rem}details{background:#fff;margin:.6rem 0;padding:.6rem 1rem}summary{cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere;font: .85rem/1.5 Consolas,monospace}
@media(max-width:600px){:root{font-size:15px}th,td{padding:.5rem}td strong{font-size:1.05rem}h1{font-size:1.35rem}}
</style><header><h1>Cloud and laptop, the same 15 questions</h1><p>Contoso Field Agent / frozen read-only evaluation</p></header><main>
''' + f'''<p>{escape(edition)}</p><p class="notice">{escape(warning)}</p><p>Judge: {escape(prepared["contract"]["options"]["eval_model"])}. Scores below are the downloaded Foundry decisions, not a local regrade. Pass rate uses the displayed resolved denominator; N/A, errors and missing results remain visible.</p>
<table id="evaluation-table"><caption>Foundry built-in pass rates</caption><thead><tr><th scope="col">Criterion</th><th scope="col">Laptop<small>{escape(models["laptop"])}</small></th><th scope="col">Cloud<small>{escape(models["cloud"])}</small></th></tr></thead><tbody>{judge_rows}</tbody></table>
<p>{links}</p><p>In Foundry, compare the laptop and cloud runs under the same evaluation. Both were submitted as precomputed screen answers, with their own real tool calls and returned evidence.</p>
<h2>Independent local code checks</h2><p>These are not Foundry judge scores. Changed or incomplete source coverage is unresolved, never promoted to a pass. The citation applies only to the four known procedures.</p>
<table><thead><tr><th scope="col">Check</th><th scope="col">Laptop</th><th scope="col">Cloud</th></tr></thead><tbody>{code_rows}</tbody></table>
<h2>Review notes, without changing the scores</h2><ul>{review}</ul>
<p>{len(differences)} of 15 cases have differing displayed text or judge decisions. Every difference is retained in the comparison JSON and case details, including source-date/reference differences.</p>
<h2>All 30 captured cases and decisions</h2>{details}<details><summary>Pre-score execution contract and original prediction hashes</summary><pre>{escape(json.dumps(prepared["contract"], indent=2))}</pre></details>
</main></html>'''


def report(directory):
    prepared = read(directory / "preflight.json")
    captured = read(directory / "captured-dataset.json")
    outputs = {runtime: read(directory / f"{runtime}-output-items.json") for runtime in ("laptop", "cloud")}
    terminals = {runtime: read(directory / f"{runtime}-run-terminal.json") for runtime in ("laptop", "cloud")}
    criteria = [item["name"].split(".", 1)[1] for item in prepared["contract"]["evaluators"]]
    rows, summary = joined_rows(captured, outputs, criteria)
    issues = aggregate_agreement(summary, terminals)
    differences = disagreements(rows)
    notes_file = directory / "review-notes.json"
    review_notes = read(notes_file) if notes_file.exists() else []
    result = {"at": now(), "status": evaluation_state(terminals, summary, issues),
              "evaluation_id": read(directory / "eval-created.json")["id"],
              "run_ids": {runtime: run["id"] for runtime, run in terminals.items()},
              "report_urls": {runtime: run.get("report_url") for runtime, run in terminals.items()},
              "source_directory": str(directory), "dataset_sha256": digest(directory / "captured-dataset.json"),
              "summary": summary, "rows": rows, "disagreements": differences,
              "service_aggregate_disagreements": issues, "portal_confirmed": False,
              "run_errors": {runtime: run.get("error") for runtime, run in terminals.items()},
              "transport_amendment": prepared.get("transport_amendment"),
              "wire_format_amendment": prepared.get("wire_format_amendment"),
              "approved_revision": prepared.get("approved_revision"),
              "review_notes": review_notes,
              "technical_continuation": read(directory / "capture-complete.json").get("technical_continuation")}
    confirmation = bound_portal_confirmation(directory / "human-portal-confirmation.json",
                                             result["evaluation_id"], result["run_ids"])
    if confirmation is not None and result["status"] == "awaiting_human_portal_confirmation":
        result.update(status="qualified", portal_confirmed=True, human_portal_confirmation=confirmation)
        prepared = {**prepared, "verified_portal_confirmation": confirmation}
    target = fresh_directory(PROJECT / ".runtime" / "delivery", "evaluation-results")
    write(target / "comparison.json", result)
    with (target / "comparison.html").open("x", encoding="utf-8") as stream:
        stream.write(render(summary, rows, prepared, terminals, issues, differences, review_notes))
    cache = ROOT / ".foundry" / "results" / (directory.name + ".json")
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists():
        write(cache, {"evaluation_id": result["evaluation_id"], "run_ids": result["run_ids"],
                      "results_file": os.path.relpath(target / "comparison.json", ROOT),
                      "dataset_sha256": result["dataset_sha256"]})
    metadata = ROOT / ".foundry" / "agent-metadata.yaml"
    if not metadata.exists():
        name = Path(prepared["environment_file"]).parent.name
        write(metadata, {"defaultEnvironment": name, "environments": {name: {
            "azd": {"environmentName": name, "service": prepared["agent"]}, "evaluationSuites": [],
            "lastEval": {"evaluationId": result["evaluation_id"], "runIds": result["run_ids"],
                         "resultFile": os.path.relpath(cache, ROOT), "generationSource": "precomputed-frozen15"}}}})
    print(json.dumps({"state": result["status"], "local_screen": str(target / "comparison.html"),
                      "comparison_json": str(target / "comparison.json"), "report_urls": result["report_urls"],
                      "summary": summary}), flush=True)
    if result["status"] not in {"awaiting_human_portal_confirmation", "qualified"}:
        raise RuntimeError("Foundry evaluation failed or has incomplete/mismatched results; report preserved, no portal pass claimed.")
    return target
