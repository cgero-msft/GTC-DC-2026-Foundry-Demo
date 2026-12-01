"use strict";
/* Proposed /floor script. Same endpoints, same event types and same element ids as today.
   Changes are display only: plainer wording, state attributes for styling, a trace headline
   and bar worked out from the four existing counters, readable tool arguments, scripted
   question buttons and a measured answer time. Nothing here starts a model or sends a trace. */
(() => {
  const $ = (id) => document.getElementById(id);
  const text = (node, value) => { node.textContent = value == null ? "UNKNOWN" : String(value); };
  const el = (tag, className, value) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) text(node, value);
    return node;
  };
  const rows = new Map();
  let observed = null, active = null, routingTimer = null, answerOrigin = null, automaticEnabled = false;
  let voiceObserved = null, voiceActive = null, voiceDraft = null;

  function controls() {
    const blocked = Boolean(active) || Boolean(voiceActive) || !observed || observed.readiness !== "READY" || Boolean(observed.active);
    $("floor-send").disabled = blocked;
    $("floor-question").disabled = Boolean(active) || Boolean(voiceActive);
    $("floor-refresh").disabled = Boolean(active) || Boolean(voiceActive);
    for (const button of document.querySelectorAll(".prompt")) button.disabled = Boolean(active) || Boolean(voiceActive);
    $("floor-voice-record").disabled = Boolean(active) || !voiceObserved?.ready || !observed || observed.readiness !== "READY" ||
      voiceActive?.phase === "transcribing" || Boolean(observed.active) && observed.active !== "floor_capture";
  }

  // "qwen2.5-7b-instruct-generic-gpu:4" reads as "Qwen-2.5-7B". An id that does not fit is shown as it is.
  function modelName(id) {
    if (typeof id !== "string" || !id.trim()) return "Not reported";
    const parts = id.split(":")[0].split("-");
    const family = parts[0].match(/^([a-z]+)(\d[\d.]*)?$/i);
    if (!family) return id;
    const size = parts.slice(1).find((part) => /^\d+(\.\d+)?b$/i.test(part));
    if (!size && !family[2]) {
      if (parts.length === 3 && /^\d+(\.\d+)*$/.test(parts[1]) && /^[a-z]+$/i.test(parts[2])) {
        return family[1].charAt(0).toUpperCase() + family[1].slice(1) + "-" + parts[1] + "-" +
          parts[2].charAt(0).toUpperCase() + parts[2].slice(1);
      }
      return id;
    }
    return family[1].charAt(0).toUpperCase() + family[1].slice(1) +
      (family[2] ? "-" + family[2] : "") + (size ? "-" + size.toUpperCase() : "");
  }

  function turnState(state, message) {
    $("floor-turn-state").dataset.state = state;
    text($("floor-turn-state"), message);
  }

  function renderStatus(value) {
    voiceObserved = value.voice?.enabled === true ? value.voice : null;
    $("floor-voice-controls").hidden = !voiceObserved;
    if (voiceObserved) {
      $("floor-voice-record").title = (voiceObserved.model || "Not reported") + " / " + (voiceObserved.provider || "Not reported");
      if (!voiceActive && !voiceDraft) text($("floor-voice-status"), voiceObserved.ready
        ? "Hold the button or Space while focused. Release to transcribe, review, then Ask. Speech: " +
          (voiceObserved.alias || voiceObserved.model || "Not reported") + " / " + (voiceObserved.provider || "Not reported")
        : voiceObserved.reason || "Speech is unavailable; typed questions still work.");
    }
    const ready = value.readiness === "READY";
    const network = value.network || {}, telemetry = value.telemetry || {};
    if (telemetry.count_scope === "local_agent_records") text($("floor-traces-title"), "Local agent traces");
    const networkState = network.verified === true && ["OFFLINE", "ONLINE"].includes(network.state) ? network.state : "UNKNOWN";

    // The two header labels keep today's exact wording; the attributes drive colour and shape.
    if (value.auto_switch === true) automaticEnabled = true;
    const automatic = automaticEnabled;
    text($("floor-runtime"), (automatic ? value.runtime || "UNKNOWN" : "LOCAL") + " · " + (value.readiness || "UNKNOWN"));
    $("floor-runtime").dataset.state = ready ? "ready" : "unknown";
    text($("floor-network"), "Network " + networkState);
    $("floor-network").dataset.state = networkState.toLowerCase();

    // One banner, shown only when something needs attention.
    const attention = value.local_warning || (value.active ? "Another question is still running. Refresh when it finishes."
      : !ready ? (value.reason || "The local model is not ready yet.") : "");
    text($("floor-readiness"), attention);
    $("floor-readiness").hidden = !attention;

    // Model facts: real values from the status call. "Served by" appears only if the server sends it.
    // The model shows as a short name worked out from its real id; the full id stays on hover.
    const facts = $("floor-model"); facts.replaceChildren();
    if (value.runtime_label) facts.append(el("dt", "", "Served by"), el("dd", "", value.runtime_label));
    const reportedModel = automatic ? answerOrigin?.model : value.model;
    const model = el("dd", "", modelName(reportedModel));
    if (reportedModel) model.title = String(reportedModel);
    else if (automatic && answerOrigin?.reason) model.title = answerOrigin.reason;
    if (automatic && answerOrigin?.source) model.dataset.source = answerOrigin.source;
    facts.append(el("dt", "", "Model"), model);

    const counts = {};
    for (const key of ["recorded", "stored", "sent", "pending"]) {
      const count = telemetry[key + "_spans"];
      counts[key] = Number.isSafeInteger(count) && count >= 0 ? count : null;
      text($("floor-" + key), counts[key] == null ? "–" : counts[key]);
    }
    const known = Object.values(counts).every((count) => count != null);
    let headline = "Trace status not checked yet.", share = 0;
    if (known && counts.recorded === 0) headline = "No traces recorded yet.";
    else if (known && counts.pending === 0 && counts.sent >= counts.recorded) {
      headline = "All " + counts.recorded + " trace records sent."; share = 1;
    } else if (known && counts.sent === 0) headline = counts.stored + " trace records stored on this laptop.";
    else if (known) {
      headline = counts.sent + " of " + counts.recorded + " sent. " + counts.pending + " waiting.";
      share = counts.sent / counts.recorded;
    }
    text($("floor-trace-headline"), headline);
    $("floor-trace-bar").style.width = Math.round(share * 100) + "%";

    const reason = telemetry.reason || "";
    text($("floor-delivery"), /\b403\b/.test(reason) ?
      "Sending is blocked (HTTP 403). Stored records are not confirmed delivered. " + reason : reason);
    text($("floor-network-reason"), network.reason || "");
  }

  async function refresh() {
    try {
      const response = await fetch("/api/floor/status", {credentials:"same-origin"});
      if (!response.ok) throw new Error("Status unavailable");
      observed = await response.json();
      renderStatus(observed);
      if (observed.auto_switch === true && routingTimer === null) {
        routingTimer = window.setInterval(refresh, 5000);
      }
    } catch (_) {
      observed = null;
      renderStatus({reason:"Status is unavailable. Refresh before asking."});
    }
    controls();
  }

  function notice(message) {
    $("floor-notice").hidden = false;
    text($("floor-notice"), message);
  }

  function formatted(node, value) {
    const source = String(value).replace(/(^|\n)[ \t]{0,3}#{1,6}[ \t]+/g, "$1");
    const pattern = /\*\*([^*]+)\*\*|__([^_]+)__|`([^`]+)`|\[([^\]]+)\]\([^)]+\)/g;
    let start = 0;
    for (const match of source.matchAll(pattern)) {
      node.append(document.createTextNode(source.slice(start, match.index)));
      node.append(el(match[1] || match[2] ? "strong" : match[3] ? "code" : "span", "", match[1] || match[2] || match[3] || match[4]));
      start = match.index + match[0].length;
    }
    node.append(document.createTextNode(source.slice(start)));
    return node;
  }

  function resultText(value, level = 0) {
    if (level > 12) return "Display nesting limit reached.";
    if (value === null) return "null";
    if (Array.isArray(value)) return value.map((item) => "- " + resultText(item, level + 1).replace(/\n/g, "\n  ")).join("\n");
    if (typeof value === "object") return Object.entries(value).map(([key, item]) =>
      key + ": " + (item !== null && typeof item === "object" ? "\n  " : "") +
        resultText(item, level + 1).replace(/\n/g, "\n  ")).join("\n");
    return String(value);
  }

  function sections(value) {
    if (!value || ![value.procedures, value.parts, value.stock].every(Array.isArray) ||
        ![...value.procedures, ...value.parts, ...value.stock].length && value.report_missing !== true) return false;
    const output = $("floor-answer"); output.replaceChildren(); output.classList.add("has-sections");
    const main = el("div", "answer-main"), side = el("div", "answer-side");

    for (const procedure of value.procedures) {
      const section = el("section");
      const prefix = String(procedure.section) + " ";
      const title = String(procedure.title).startsWith(prefix) ? String(procedure.title).slice(prefix.length) : procedure.title;
      section.append(el("p", "eyebrow", "Procedure"), el("h3", "", title),
        el("p", "source", procedure.manual + " §" + procedure.section),
        automaticEnabled ? formatted(el("div", "floor-procedure-text"), procedure.text) : el("div", "floor-procedure-text", procedure.text));
      main.append(section);
    }
    if (!value.procedures.length && value.report_missing === true) {
      const section = el("section"); section.append(el("p", "eyebrow", "Procedure"), el("h3", "", "Not reported")); main.append(section);
    }
    if (value.parts.length || value.report_missing === true) {
      const section = el("section"); section.append(el("p", "eyebrow", "Part"));
      if (!value.parts.length) section.append(el("p", "", "Not reported"));
      for (const part of value.parts) {
        const line = el("p", "floor-part");
        line.append(el("b", "", part.part_number), document.createTextNode("  " + part.description + " · " + part.unit_price),
          el("span", "", "From " + part.sources.join(", ")));
        section.append(line);
      }
      side.append(section);
    }
    for (const stock of value.stock) {
      const section = el("section");
      section.append(el("p", "eyebrow", "Stock"), el("h3", "", stock.part_number + " · " + stock.description),
        el("p", "source", "Inventory as of " + (stock.date || "date not verified") + " · " + stock.source));
      const table = el("table"), head = el("thead"), headings = el("tr"), body = el("tbody");
      for (const label of ["Location", "On hand"]) { const cell = el("th", "", label); cell.scope = "col"; headings.append(cell); }
      head.append(headings); table.append(head);
      for (const item of stock.rows) {
        const row = el("tr"), location = el("th", "", item.location), quantity = el("td", "", item.qty);
        location.scope = "row"; row.dataset.empty = String(Number(item.qty) === 0);
        row.append(location, quantity); body.append(row);
      }
      table.append(body); section.append(table); side.append(section);
    }
    if (!value.stock.length && value.report_missing === true) {
      const section = el("section"); section.append(el("p", "eyebrow", "Stock"), el("p", "", "Not reported")); side.append(section);
    }
    for (const note of value.notes || []) main.append(el("p", "", note));
    if (main.children.length) output.append(main);
    if (side.children.length) output.append(side);
    return true;
  }

  function readable(argumentsValue) {
    if (typeof argumentsValue === "string") {
      if (!automaticEnabled) return argumentsValue;
      try { argumentsValue = JSON.parse(argumentsValue); }
      catch (_) { return "Arguments: Not reported in a supported format"; }
    }
    if (!argumentsValue || typeof argumentsValue !== "object" || Array.isArray(argumentsValue)) return JSON.stringify(argumentsValue);
    return Object.entries(argumentsValue).map(([key, item]) =>
      key + ": " + (typeof item === "string" ? "“" + item + "”" : JSON.stringify(item))).join("   ");
  }

  function tool(event) {
    $("floor-tool-empty").hidden = true;
    let row = rows.get(event.occurrence_id);
    if (!row) {
      if (rows.size >= 128) { notice("Tool display limit reached. Activity may be incomplete."); return; }
      row = document.createElement("li");
      rows.set(event.occurrence_id, row);
      $("floor-tools").append(row);
    }
    row.replaceChildren();
    const running = event.type === "tool_start";
    row.dataset.state = running ? "running" : "done";
    const names = automaticEnabled ? event.name.split("___") : [event.name];
    row.append(el("strong", "", names[names.length - 1]));
    if (automaticEnabled) row.append(el("span", "tool-server", "Server: " + (names.length > 1 ? names.slice(0, -1).join("___") : "Not reported")));
    row.append(el("p", "state", running ? "Running" : "Done" + (event.start_observed ? "" : " · start not observed")));
    if ("arguments" in event && (!automaticEnabled || event.arguments != null)) row.append(el("code", "", readable(event.arguments)));
    else if (automaticEnabled) row.append(el("code", "", "Arguments: Not reported"));
    if ("result" in event) {
      const details = el("details");
      const body = automaticEnabled ? formatted(el("pre"), resultText(event.result)) :
        el("pre", "", typeof event.result === "string" ? event.result : JSON.stringify(event.result, null, 2));
      details.append(el("summary", "", "Show the tool's result"), body); row.append(details);
    }
  }

  function seconds() {
    const started = Number($("floor-answer").getAttribute("data-turn-started-at"));
    const ready = Number($("floor-answer").getAttribute("data-verified-at"));
    return started && ready && ready >= started ? ((ready - started) / 1000).toFixed(1) : null;
  }

  async function ask(question, speechId = null) {
    if (active || $("floor-send").disabled) return;
    const controller = new AbortController(); active = controller; voiceDraft = null;
    let answered = false, done = false, failed = false;
    rows.clear(); $("floor-tools").replaceChildren(); $("floor-tool-empty").hidden = false;
    $("floor-notice").hidden = true;
    answerOrigin = null; $("floor-answer-origin").hidden = true;
    $("floor-assistant").hidden = true; text($("floor-summary"), "");
    $("floor-answer").setAttribute("data-turn-started-at", String(Date.now()));
    $("floor-answer").setAttribute("data-verified-ready", "false");
    $("floor-answer").setAttribute("data-verified-at", "");
    $("floor-answer").setAttribute("data-summary-complete-at", "");
    text($("floor-question-sent"), question);   // kept in the page for checks that read it; never shown
    $("floor-answer").classList.remove("has-sections");
    text($("floor-answer"), "Working. The procedure and stock appear here as soon as the tools return.");
    text($("floor-mechanics"), "");
    turnState("working", automaticEnabled ? "Waiting for the observed runtime." : "Working on this laptop.");
    $("floor-answer").setAttribute("aria-busy", "true"); controls();
    try {
      const response = await fetch("/api/floor/chat", {method:"POST", credentials:"same-origin",
        headers:{"Content-Type":"application/json", "Accept":"text/event-stream"},
        body:JSON.stringify({question, ...(speechId ? {voice_transcript_id:speechId} : {})}), signal:controller.signal});
      if (!response.ok) {
        const failure = await response.json();
        notice(failure.error || "The question was not accepted.");
        return;
      }
      if (!response.headers.get("content-type")?.startsWith("text/event-stream")) throw new Error("Invalid stream");
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let buffer = "";
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, {stream:true});
        if (buffer.length > 200000) throw new Error("Stream bound exceeded");
        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
          const line = frame.split("\n").find((value) => value.startsWith("data: "));
          if (!line) continue;
          const event = JSON.parse(line.slice(6));
          if (event.type === "tool_start" || event.type === "tool_result") tool(event);
          else if (event.type === "model") {
            if ($("floor-answer").getAttribute("data-verified-ready") !== "true") turnState("working", (automaticEnabled ? "Working. Model step" : "Working on this laptop. Model step") +
              (Number.isSafeInteger(event.request_index) ? " " + event.request_index : "") + ".");
          } else if (event.type === "answer" || event.type === "verified_answer") {
            if (automaticEnabled && ["LOCAL", "CLOUD"].includes(event.runtime)) {
              answerOrigin = {runtime:event.runtime, model:event.response_model || null,
                source:event.response_model_source || "not_reported", reason:event.response_model_reason};
              text($("floor-answer-origin"), "Answered by " + answerOrigin.runtime + " · " + modelName(answerOrigin.model));
              $("floor-answer-origin").hidden = false;
            }
            const answer = typeof event.answer === "string" ? event.answer : "";
            const lines = Array.isArray(event.verified_visible_lines) ? event.verified_visible_lines.filter((value) => typeof value === "string").join("\n") : "";
            if (answer.trim() || lines.trim()) {
              answered = true;
              if (!sections(event.sections)) { $("floor-answer").classList.remove("has-sections"); text($("floor-answer"), answer || lines); }
              if ($("floor-answer").getAttribute("data-verified-ready") !== "true") {
                $("floor-answer").setAttribute("data-verified-ready", "true");
                $("floor-answer").setAttribute("data-verified-at", String(Date.now()));
              }
              $("floor-answer").setAttribute("aria-busy", "false");
              $("floor-mechanics").dataset.state = event.mechanics_pass === true ? "ok" : "warn";
              text($("floor-mechanics"), event.mechanics_pass === true ? (automaticEnabled ? "Tool results received" : "Native tools used")
                : event.mechanics_pass === false ? "Check incomplete" : "");
            }
            if (event.type === "answer") {
              const summary = typeof event.summary_text === "string" ? event.summary_text : "";
              text($("floor-summary"), summary); $("floor-assistant").hidden = !summary.trim();
              if (!$("floor-answer").getAttribute("data-summary-complete-at")) {
                $("floor-answer").setAttribute("data-summary-complete-at", String(Date.now()));
              }
            }
          } else if (event.type === "summary_delta") {
            if ($("floor-answer").getAttribute("data-verified-ready") === "true" && typeof event.text === "string") {
              text($("floor-summary"), event.text); $("floor-assistant").hidden = !event.text.trim();
            }
          } else if (event.type === "summary_dropped") {
            text($("floor-summary"), ""); $("floor-assistant").hidden = true;
            $("floor-answer").setAttribute("data-summary-complete-at", String(Date.now()));
          } else if (event.type === "summary_complete") {
            const summary = typeof event.text === "string" ? event.text : "";
            text($("floor-summary"), summary); $("floor-assistant").hidden = !summary.trim();
            $("floor-answer").setAttribute("data-summary-complete-at", String(Date.now()));
          } else if (event.type === "warning" || event.type === "error") {
            if (event.type === "error") failed = true;
            notice(event.message || "Something could not be checked.");
          }
          else if (event.type === "done") done = true;
        }
      }
      if (!done) notice("The answer stream ended early. Check what is shown before asking again.");
    } catch (_) {
      notice("The answer stream stopped. Check what is shown before asking again.");
    } finally {
      controller.abort(); active = null;
      $("floor-answer").setAttribute("aria-busy", "false");
      if (!answered) { $("floor-answer").classList.remove("has-sections"); text($("floor-answer"), "No answer was returned for this question."); }
      const elapsed = seconds();
      if (done && answered && !failed) {
        const label = automaticEnabled ? "Answered" : "Answered on this laptop";
        turnState("done", elapsed ? label + " in " + elapsed + " seconds." : label + ".");
      }
      else turnState("stopped", "Stopped before the answer was complete.");
      await refresh();
    }
  }

  async function stopVoice(cancel = false) {
    const session = voiceActive;
    if (!session) return;
    session.stopRequested = true; session.cancelRequested ||= cancel;
    if (!session.acknowledged || session.stopPosted && (!session.cancelRequested || session.cancelPosted)) return;
    session.stopPosted = true;
    if (session.cancelRequested) session.cancelPosted = true;
    try {
      const response = await fetch("/api/floor/voice/stop", {method:"POST", credentials:"same-origin",
        headers:{"Content-Type":"application/json"}, body:JSON.stringify({cancel:session.cancelRequested}), keepalive:true});
      if (!response.ok) notice("Speech stop could not be confirmed; capture remains bounded to 30 seconds.");
    } catch (_) {
      notice("Speech stop could not be confirmed; capture remains bounded to 30 seconds.");
    }
  }

  async function startVoice() {
    if (active || voiceActive || $("floor-voice-record").disabled) return;
    const session = {controller:new AbortController(), phase:"starting", acknowledged:false, stopRequested:false, stopPosted:false};
    voiceActive = session; voiceDraft = null;
    text($("floor-voice-status"), "Starting local microphone capture. Release when finished."); controls();
    let final = false, done = false, failed = false;
    try {
      const response = await fetch("/api/floor/voice/capture", {method:"POST", credentials:"same-origin",
        headers:{"Content-Type":"application/json", "Accept":"text/event-stream"},
        body:JSON.stringify({explicit_action:true}), signal:session.controller.signal});
      if (!response.ok) { const failure = await response.json(); throw new Error(failure.error || "Speech request was not accepted."); }
      if (!response.headers.get("content-type")?.startsWith("text/event-stream")) throw new Error("Invalid speech stream");
      const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = "";
      while (true) {
        const chunk = await reader.read(); if (chunk.done) break;
        buffer += decoder.decode(chunk.value, {stream:true});
        if (buffer.length > 200000) throw new Error("Speech stream bound exceeded");
        let boundary;
        while ((boundary = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
          const line = frame.split("\n").find((value) => value.startsWith("data: ")); if (!line) continue;
          const event = JSON.parse(line.slice(6));
          if (event.type === "capture_started") {
            session.acknowledged = true;
            text($("floor-voice-status"), "Microphone starting. Wait for Recording, then speak while holding.");
            if (session.stopRequested) void stopVoice(session.cancelRequested);
          } else if (event.type === "recording") {
            session.phase = "recording";
            $("floor-voice-record").dataset.state = "recording";
            text($("floor-voice-record"), "Release to transcribe");
            text($("floor-voice-status"), "Recording on this laptop. Release when finished.");
          } else if (event.type === "transcribing") {
            session.phase = "transcribing";
            text($("floor-voice-status"), "Transcribing locally. Nothing is sent to the agent yet."); controls();
          } else if (event.type === "final_transcript") {
            if (typeof event.text !== "string" || typeof event.voice_transcript_id !== "string" || final) throw new Error("Invalid final speech preview");
            $("floor-question").value = event.text;
            voiceDraft = {text:event.text, id:event.voice_transcript_id}; final = true;
            text($("floor-voice-status"), "Transcript ready. Review or edit it, then press Ask. Nothing was corrected or sent automatically.");
          } else if (event.type === "error") {
            failed = true; notice(event.message || "Local speech failed; no transcript substituted.");
          } else if (event.type === "done") done = true;
        }
      }
      if (!done || !final || failed) { voiceDraft = null; notice("Speech did not complete. Review any text before typing or capturing again."); }
    } catch (_) {
      voiceDraft = null; notice("Local speech stopped. Verify the microphone/device and speech worker. No cloud speech fallback was used.");
    } finally {
      session.controller.abort(); voiceActive = null;
      $("floor-voice-record").dataset.state = "idle"; text($("floor-voice-record"), "Hold to record");
      controls(); await refresh(); if (final && !failed) $("floor-question").focus();
    }
  }

  $("floor-voice-record").addEventListener("pointerdown", (event) => {
    event.preventDefault(); $("floor-voice-record").focus(); $("floor-voice-record").setPointerCapture?.(event.pointerId); void startVoice();
  });
  $("floor-voice-record").addEventListener("pointerup", () => { void stopVoice(); });
  $("floor-voice-record").addEventListener("pointercancel", () => { void stopVoice(true); });
  $("floor-voice-record").addEventListener("keydown", (event) => {
    if (event.key === " ") { event.preventDefault(); if (!event.repeat) void startVoice(); }
  });
  $("floor-voice-record").addEventListener("keyup", (event) => {
    if (event.key === " ") { event.preventDefault(); void stopVoice(); }
  });
  $("floor-voice-record").addEventListener("blur", () => {
    if (voiceActive && !voiceActive.stopRequested) void stopVoice(true);
  });
  window.addEventListener("blur", () => { if (voiceActive) void stopVoice(true); });
  $("floor-question").addEventListener("input", () => { voiceDraft = null; });
  $("floor-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const value = $("floor-question").value;
    const preview = voiceDraft && voiceDraft.text === value ? voiceDraft : null;
    const question = preview ? value : value.trim();
    if (question.trim()) ask(question, preview?.id);
  });
  for (const button of document.querySelectorAll(".prompt")) button.addEventListener("click", () => {
    voiceDraft = null; $("floor-question").value = button.dataset.prompt; $("floor-question").focus();
  });
  $("floor-refresh").addEventListener("click", refresh);
  window.addEventListener("pagehide", () => {
    if (active) active.abort();
    if (voiceActive) { void stopVoice(true); voiceActive.controller.abort(); }
    if (routingTimer !== null) window.clearInterval(routingTimer);
  });
  refresh();
})();
