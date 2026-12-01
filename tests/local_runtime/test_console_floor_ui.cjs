"use strict";
// Execute the vendored UI with a tiny DOM and injected fetch streams; no runtime starts.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "..", "..", "src", "local_runtime", "static", "floor.js"), "utf8");

class Element {
  constructor(tag = "div") {
    this.tagName = tag;
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.content = "";
    this.dataset = {};
    this.style = {};
    this.open = false;
    const classes = new Set();
    this.classList = {add:(value) => classes.add(value), remove:(value) => classes.delete(value),
      contains:(value) => classes.has(value)};
  }
  set textContent(value) { this.content = String(value); this.children = []; }
  get textContent() { return this.content + this.children.map((node) => node.textContent).join(""); }
  set innerHTML(_) { throw new Error("HTML injection sink used"); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.content = ""; this.children = nodes; }
  setAttribute(key, value) { this.attributes[key] = value; }
  getAttribute(key) { return this.attributes[key] ?? null; }
  addEventListener(key, callback) { this.listeners[key] = callback; }
  dispatch(key, details = {}) { this.listeners[key]({preventDefault() {}, ...details}); }
  focus() { this.focused = true; }
}

async function until(condition) {
  for (let index = 0; index < 100; index++) {
    if (condition()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.fail("UI did not reach the expected state");
}

function fixture(initialStatus) {
  const nodes = new Map(), calls = [], pageListeners = {}, timers = new Map();
  const prompts = [new Element("button"), new Element("button")];
  prompts[0].dataset.prompt = 'Exact previously tested question "with quotes".';
  const $ = (id) => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  let observed = initialStatus, stream, speechStream;
  $("floor-send").disabled = true;
  const fetch = async (url, options = {}) => {
    calls.push({url, options});
    if (url === "/api/floor/status") return Response.json(observed);
    if (url === "/api/floor/voice/stop") return Response.json({state:"stopping"});
    if (url === "/api/floor/voice/capture") return new Response(new ReadableStream({start(controller) { speechStream = controller; }}), {
      headers:{"content-type":"text/event-stream; charset=utf-8"},
    });
    assert.equal(url, "/api/floor/chat");
    return new Response(new ReadableStream({start(controller) { stream = controller; }}), {
      headers:{"content-type":"text/event-stream; charset=utf-8"},
    });
  };
  vm.runInNewContext(script, {
    document:{getElementById:$, createElement:(tag) => new Element(tag),
      createTextNode:(value) => { const node = new Element("#text"); node.textContent = value; return node; },
      querySelectorAll:(selector) => { assert.equal(selector, ".prompt"); return prompts; }},
    window:{addEventListener:(key, callback) => { pageListeners[key] = callback; },
      setInterval:(callback) => { timers.set(1, callback); return 1; },
      clearInterval:(id) => timers.delete(id)},
    fetch, AbortController, TextDecoder,
  });
  return {
    $, calls, prompts, timers,
    setStatus(value) { observed = value; },
    emit(value) { stream.enqueue(new TextEncoder().encode("data: " + JSON.stringify(value) + "\n\n")); },
    close() { stream.close(); },
    emitSpeech(value) { speechStream.enqueue(new TextEncoder().encode("data: " + JSON.stringify(value) + "\n\n")); },
    closeSpeech() { speechStream.close(); },
    pageEvent(name) { pageListeners[name]?.(); },
    fail() { stream.error(new Error("Private transport diagnostics")); },
  };
}

const ready = {
  readiness:"READY", model:"fixture-local", provider:"fixture-provider",
  network:{state:"OFFLINE", verified:false},
  telemetry:{recorded_spans:4, stored_spans:4, sent_spans:0, pending_spans:4, reason:"HTTP 403 ingestion blocked."},
};

test("PTT release-before-ack is bounded and raw transcript waits for explicit Ask", async () => {
  const ui = fixture({...ready, voice:{enabled:true, ready:true, model:"actual-asr", provider:"CPUExecutionProvider"}}), $ = ui.$;
  await until(() => !$("floor-voice-record").disabled);
  assert.equal($("floor-voice-controls").hidden, false);
  $("floor-voice-record").dispatch("keydown", {key:" "});
  await until(() => ui.calls.some((c) => c.url === "/api/floor/voice/capture"));
  $("floor-voice-record").dispatch("keyup", {key:" "});
  assert.equal(ui.calls.filter((c) => c.url === "/api/floor/voice/stop").length, 0);
  ui.emitSpeech({type:"capture_started"});
  await until(() => ui.calls.some((c) => c.url === "/api/floor/voice/stop"));
  assert.equal(JSON.parse(ui.calls.find((c) => c.url === "/api/floor/voice/stop").options.body).cancel, false);
  ui.emitSpeech({type:"recording"});
  ui.emitSpeech({type:"transcribing"});
  const raw = " Pump 3 E42.\n";
  ui.emitSpeech({type:"final_transcript", text:raw, voice_transcript_id:"actual-preview"});
  ui.emitSpeech({type:"done"}); ui.closeSpeech();
  await until(() => $("floor-question").value === raw && !$("floor-send").disabled);
  assert.equal(ui.calls.some((c) => c.url === "/api/floor/chat"), false);
  $("floor-form").dispatch("submit");
  await until(() => ui.calls.some((c) => c.url === "/api/floor/chat"));
  assert.deepEqual(JSON.parse(ui.calls.find((c) => c.url === "/api/floor/chat").options.body), {question:raw, voice_transcript_id:"actual-preview"});
  ui.emit({type:"answer", answer:"Fixture", verified_visible_lines:["Fixture"]}); ui.emit({type:"done"}); ui.close();
});

test("edited speech becomes typed text and a later cancel is delivered after normal stop", async () => {
  const ui = fixture({...ready, voice:{enabled:true, ready:true}}), $ = ui.$;
  await until(() => !$("floor-voice-record").disabled);
  $("floor-voice-record").dispatch("pointerdown", {pointerId:1});
  await until(() => ui.calls.some((c) => c.url === "/api/floor/voice/capture"));
  ui.emitSpeech({type:"capture_started"});
  ui.emitSpeech({type:"recording"});
  await until(() => $("floor-voice-record").dataset.state === "recording");
  $("floor-voice-record").dispatch("pointerup");
  await until(() => ui.calls.some((c) => c.url === "/api/floor/voice/stop"));
  ui.emitSpeech({type:"transcribing"});
  await until(() => $("floor-voice-status").textContent.startsWith("Transcribing"));
  ui.pageEvent("blur");
  await until(() => ui.calls.filter((c) => c.url === "/api/floor/voice/stop").length === 2);
  assert.equal(JSON.parse(ui.calls.filter((c) => c.url === "/api/floor/voice/stop")[1].options.body).cancel, true);
  ui.emitSpeech({type:"error", message:"Cancelled."}); ui.closeSpeech();
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = " Edited question "; $("floor-question").dispatch("input");
  $("floor-form").dispatch("submit");
  await until(() => ui.calls.some((c) => c.url === "/api/floor/chat"));
  assert.deepEqual(JSON.parse(ui.calls.find((c) => c.url === "/api/floor/chat").options.body), {question:"Edited question"});
  ui.emit({type:"answer", answer:"Fixture", verified_visible_lines:["Fixture"]}); ui.emit({type:"done"}); ui.close();
});

test("live tool callbacks render as text before final verified lines; callback errors do not erase them", async () => {
  const ui = fixture(ready), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  assert.equal($("floor-network").textContent, "Network UNKNOWN");
  assert.equal($("floor-stored").textContent, "4");
  assert.equal($("floor-sent").textContent, "0");
  assert.match($("floor-delivery").textContent, /Sending is blocked \(HTTP 403\)/);
  $("floor-question").value = "E42 fixture";
  $("floor-form").dispatch("submit");
  await until(() => ui.calls.some((call) => call.url === "/api/floor/chat"));
  assert.equal($("floor-send").disabled, true);
  const request = ui.calls.find((call) => call.url === "/api/floor/chat");
  assert.equal(request.options.credentials, "same-origin");
  assert.equal(request.options.body, JSON.stringify({question:"E42 fixture"}));
  ui.emit({type:"model", request_index:1, model:"fixture-local"});
  await until(() => $("floor-turn-state").textContent === "Working on this laptop. Model step 1.");
  ui.emit({type:"tool_start", occurrence_id:"ui-tool-1", name:"read_fixture", arguments:{code:"E42"}});
  await until(() => $("floor-tools").children.length === 1);
  assert.match($("floor-tools").textContent, /Running/);
  assert.match($("floor-answer").textContent, /Working/);
  const literal = '<img src=x onerror="privateScript()"> E42 actual result';
  ui.emit({type:"tool_result", occurrence_id:"ui-tool-1", name:"read_fixture", start_observed:true,
    arguments:{code:"E42"}, result:{text:literal}});
  await until(() => $("floor-tools").textContent.includes(literal.replaceAll('"', '\\"')));
  assert.equal($("floor-tools").children.length, 1);
  const details = $("floor-tools").children[0].children.find((node) => node.tagName === "details");
  assert.ok(details, "Full actual result remains expandable");
  assert.equal(details.open, false);
  assert.equal(details.children[1].tagName, "pre");
  ui.emit({type:"delta", text:"Private raw model draft"});
  ui.emit({type:"answer", answer:literal, verified_visible_lines:[literal], mechanics_pass:false});
  ui.emit({type:"warning", message:"A callback failed; verified lines remain visible."});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  assert.equal($("floor-answer").textContent, literal);
  assert.equal($("floor-answer").children.length, 0);
  assert.match($("floor-mechanics").textContent, /Check incomplete/);
  assert.match($("floor-notice").textContent, /callback failed/);
  assert.equal($("floor-answer").attributes["aria-busy"], "false");
  await until(() => !$("floor-send").disabled);
});

test("missing status stays UNKNOWN, blocks asking, and only explicit verified observations show OFFLINE", async () => {
  const ui = fixture({network:{state:"OFFLINE", verified:false}, telemetry:{stored_spans:true, sent_spans:-1}}), $ = ui.$;
  await until(() => $("floor-runtime").textContent === "LOCAL · UNKNOWN");
  assert.equal($("floor-send").disabled, true);
  assert.equal($("floor-network").textContent, "Network UNKNOWN");
  assert.equal($("floor-stored").textContent, "\u2013");
  assert.equal($("floor-sent").textContent, "\u2013");
  $("floor-question").value = "No hidden model start";
  $("floor-form").dispatch("submit");
  assert.equal(ui.calls.length, 1);
  ui.setStatus({...ready, active:"chat", network:{state:"OFFLINE", verified:true}});
  $("floor-refresh").dispatch("click");
  await until(() => $("floor-network").textContent === "Network OFFLINE");
  assert.equal($("floor-send").disabled, true);
  assert.match($("floor-readiness").textContent, /Another question is still running/);
});

test("a failed stream keeps a returned answer and never displays private transport exceptions", async () => {
  const ui = fixture(ready), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "E42"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.emit({type:"answer", answer:"Verified line survives.", mechanics_pass:true});
  await until(() => $("floor-answer").textContent === "Verified line survives.");
  ui.fail();
  await until(() => $("floor-turn-state").dataset.state === "stopped");
  assert.equal($("floor-answer").textContent, "Verified line survives.");
  assert.match($("floor-notice").textContent, /answer stream stopped/);
  assert.doesNotMatch($("floor-notice").textContent, /Private transport/);
  assert.equal(ui.calls.filter((call) => call.url === "/api/floor/chat").length, 1);
});

test("verified structured sections show one part, exact procedure, table and one inventory date", async () => {
  const ui = fixture(ready), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "Z19"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  const literal = '<b>Exact returned manual text</b>';
  ui.emit({type:"answer", answer:"old flat representation", mechanics_pass:true, sections:{
    procedures:[{title:"2.8 Fault Z19",section:"2.8",manual:"Fixture manual",text:literal}],
    parts:[{part_number:"KIT-X",description:"Fixture kit",unit_price:7,sources:["find_part","check_stock"]}],
    stock:[{part_number:"KIT-X",description:"Fixture kit",date:"2026-02-01",source:"check_stock",rows:[
      {location:"TRUCK-4",qty:0},{location:"DEPOT-C",qty:2}]}], notes:[],
  }});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  const answer = $("floor-answer").textContent;
  assert.ok(answer.includes(literal));
  assert.equal(answer.split("2026-02-01").length - 1, 1);
  assert.equal(answer.split("Fixture kit").length - 1, 2);
  assert.equal(answer.split("Fixture manual §2.8").length - 1, 1);
  assert.ok(answer.indexOf("TRUCK-4") < answer.indexOf("DEPOT-C"));
  assert.equal($("floor-answer").children[1].children[1].children[3].tagName, "table");
  assert.ok(!answer.includes("old flat representation"));
});

test("verified content appears before summary completion and a dropped summary leaves no notice or retry", async () => {
  const ui = fixture(ready), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "Fixture stock"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.emit({type:"verified_answer",answer:"Current verified facts.",mechanics_pass:true});
  await until(() => $("floor-answer").getAttribute("data-verified-ready") === "true");
  assert.equal($("floor-answer").textContent, "Current verified facts.");
  assert.equal($("floor-send").disabled, true, "Summary has not finished and stream stays active");
  assert.equal($("floor-answer").attributes["aria-busy"], "false");
  ui.emit({type:"summary_delta",text:"A validated sentence."});
  await until(() => !$("floor-assistant").hidden);
  assert.equal($("floor-summary").textContent, "A validated sentence.");
  ui.emit({type:"summary_dropped"});
  await until(() => $("floor-assistant").hidden);
  assert.equal($("floor-summary").textContent, "");
  assert.equal($("floor-notice").hidden, true);
  assert.equal($("floor-answer").textContent, "Current verified facts.");
  ui.emit({type:"answer",answer:"Current verified facts.",summary_text:"",mechanics_pass:true});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  assert.equal($("floor-assistant").hidden, true);
  assert.equal(ui.calls.filter((call) => call.url === "/api/floor/chat").length, 1);
});

test("scripted prompts fill without sending, and disable while an answer is active", async () => {
  const ui = fixture(ready), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  ui.prompts[0].dispatch("click");
  assert.equal($("floor-question").value, ui.prompts[0].dataset.prompt);
  assert.equal($("floor-question").focused, true);
  assert.equal(ui.calls.length, 1);
  $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  assert.ok(ui.prompts.every((button) => button.disabled));
  ui.emit({type:"answer",answer:"Verified line.",mechanics_pass:true});
  ui.emit({type:"done"}); ui.close();
  await until(() => !ui.prompts[0].disabled);
  assert.equal($("floor-mechanics").textContent, "Native tools used");
});

test("trace progress changes only with observed counts and never claims portal arrival", async () => {
  const ui = fixture({...ready, model:"qwen2.5-7b-instruct-generic-gpu:4"}), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  assert.equal($("floor-trace-headline").textContent, "4 trace records stored on this laptop.");
  assert.equal($("floor-trace-bar").style.width, "0%");
  assert.equal($("floor-model").children[1].textContent, "Qwen-2.5-7B");
  assert.equal($("floor-model").children[1].title, "qwen2.5-7b-instruct-generic-gpu:4");
  assert.ok(!$("floor-model").textContent.includes("Served by"));
  ui.setStatus({...ready, network:{state:"ONLINE",verified:true},
    telemetry:{recorded_spans:4,stored_spans:0,sent_spans:4,pending_spans:0}});
  $("floor-refresh").dispatch("click");
  await until(() => $("floor-trace-bar").style.width === "100%");
  assert.equal($("floor-trace-headline").textContent, "All 4 trace records sent.");
  assert.doesNotMatch($("floor-trace-headline").textContent, /arrived|delivered|portal/i);
  assert.equal($("floor-network").dataset.state, "online");
  assert.equal(ui.calls.length, 2, "No status polling or model request was added");
});

test("automatic routing labels the completed answer's real origin despite a different current route", async () => {
  const ui = fixture({...ready,auto_switch:true,runtime:"CLOUD"}), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  assert.equal(ui.timers.size, 1);
  $("floor-question").value = "Read-only question"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.emit({type:"answer",answer:"Local result completed after network returned.",mechanics_pass:true,
    runtime:"LOCAL",response_model:"actual-native-response"});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  await until(() => !$("floor-send").disabled);
  assert.equal($("floor-runtime").textContent, "CLOUD · READY");
  assert.equal($("floor-answer-origin").textContent, "Answered by LOCAL · actual-native-response");
  assert.equal($("floor-model").children[1].title, "actual-native-response");
  assert.ok(!$("floor-turn-state").textContent.includes("on this laptop"));
});

test("a failed routing-status poll cannot relabel a completed cloud answer as local", async () => {
  const ui = fixture({...ready,auto_switch:true,runtime:"CLOUD"}), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "Cloud read-only question"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.setStatus(null);
  await ui.timers.get(1)();
  assert.equal($("floor-runtime").textContent, "UNKNOWN · UNKNOWN");
  ui.emit({type:"answer",answer:"Completed hosted response.",runtime:"CLOUD",response_model:null});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  assert.equal($("floor-answer-origin").textContent, "Answered by CLOUD · Not reported");
  assert.ok(!$("floor-turn-state").textContent.includes("on this laptop"));
});

test("cloud uses readable model/tool labels, decoded arguments/results, and safe shared answer blocks", async () => {
  const ui = fixture({...ready,auto_switch:true,runtime:"CLOUD"}), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "Fixture stock and procedure"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.emit({type:"tool_start",occurrence_id:"cloud-1",name:"parts___check_stock"});
  await until(() => $("floor-tools").children.length === 1);
  assert.ok($("floor-tools").textContent.includes("Arguments: Not reported"));
  ui.emit({type:"tool_result",occurrence_id:"cloud-1",name:"parts___check_stock",start_observed:true,
    arguments:'{"part_number":"KIT-X"}',result:{part_number:"KIT-X",stock:[{location:"TRUCK-4",qty:2}]}});
  ui.emit({type:"answer",runtime:"CLOUD",response_model:"nemotron-3-ultra",
    response_model_source:"foundry.agent.version.14.definition.model",mechanics_pass:true,answer:"Structured facts",sections:{
      procedures:[{manual:"Fixture manual",section:"2.8",title:"2.8 Fault Z19",text:'**Isolate** the fixture.\n1. Literal <img src=x onerror="bad()">.'}],
      parts:[{part_number:"KIT-X",description:"Fixture kit",unit_price:12,sources:["check_stock"]}],
      stock:[{part_number:"KIT-X",description:"Fixture kit",date:"2026-10-30",source:"check_stock",rows:[{location:"TRUCK-4",qty:2}]}],notes:[],report_missing:true}});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "done");
  await until(() => !$("floor-send").disabled);
  assert.equal($("floor-model").children[1].textContent, "Nemotron-3-Ultra");
  assert.equal($("floor-model").children[1].title, "nemotron-3-ultra");
  assert.equal($("floor-model").children[1].dataset.source, "foundry.agent.version.14.definition.model");
  const row = $("floor-tools").children[0];
  assert.equal(row.children[0].textContent, "check_stock");
  assert.equal(row.children[1].textContent, "Server: parts");
  assert.ok(row.textContent.includes('part_number: “KIT-X”'));
  assert.ok(row.textContent.includes("location: TRUCK-4"));
  assert.ok(!row.textContent.includes('\\"'));
  assert.ok(!$("floor-answer").textContent.includes("**"));
  assert.ok($("floor-answer").textContent.includes('Literal <img src=x onerror="bad()">'));
  assert.equal($("floor-mechanics").textContent, "Tool results received");
});

test("an error cannot turn green even if an old server also sends an answer and done", async () => {
  const ui = fixture({...ready,auto_switch:true,runtime:"LOCAL"}), $ = ui.$;
  await until(() => !$("floor-send").disabled);
  $("floor-question").value = "Read-only question"; $("floor-form").dispatch("submit");
  await until(() => ui.calls.length === 2);
  ui.emit({type:"error",message:"Local model stopped."});
  ui.emit({type:"answer",answer:"No verified result.",mechanics_pass:false,runtime:"LOCAL",response_model:null});
  ui.emit({type:"done"}); ui.close();
  await until(() => $("floor-turn-state").dataset.state === "stopped");
  assert.ok(!$("floor-turn-state").textContent.startsWith("Answered"));
  assert.ok($("floor-notice").textContent.includes("Local model stopped"));
});
