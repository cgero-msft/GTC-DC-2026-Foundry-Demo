# Demo walkthrough

Five scenarios, in the order they were shown. Scenario 1 needs only the README's
local quickstart. The others need the [Azure setup](cloud-setup.md).

Use only the supplied synthetic questions and data. The commands assume `$py` is
`.runtime\venv\Scripts\python.exe` in this clone. Keep the terminal open while
the page is running.

## 1. A typed answer from the local model

```powershell
& $py scripts\demo.py local run
```

1. Open http://127.0.0.1:8765/floor.
2. Click the Pump 3 / E42 button. It fills in the question but does not send it.
3. Click **Ask**.

**You should see** the tool calls as they happen, then the procedure from the
manual, the seal kit part and the stock at each location, including locations
with zero stock. The page labels the model and runtime that actually produced
the answer.

Good to know:

- The model runs in its own private worker and must already be downloaded. This
  command does not download a model, install a provider or change your adapters.
- If the model cannot start, or memory runs short, the page shows a failure. It
  never shows a made-up answer.

## 2. Cloud, then offline, then cloud, on one page

Stop the console from scenario 1 first. Then start with automatic switching:

```powershell
& $py scripts\demo.py local run --environment gtc-demo --snapshot .runtime\cloud-snapshot --auto-switch
```

1. While online, ask the pump question. **You should see** the CLOUD label and
   the cloud model's name on the answer.
2. Disconnect: unplug Ethernet or the dock, and turn on airplane mode. The page
   never disables a network adapter for you.
3. Wait for the page to show **OFFLINE**, then ask again. **You should see** the
   local model answer, with no manual switch.
4. Reconnect, wait for **ONLINE**, and ask a third time. **You should see** the
   hosted agent answer again.

Good to know:

- The page decides it is offline from the state of the physical adapter **and** a
  connection test to your project's telemetry endpoint. A random website being
  down does not count.
- If the network drops in the middle of a cloud answer, that turn ends with a
  plain failure. It is not asked again for you.
- If the page cannot tell whether the network is up, or memory is unsafe, it says
  so. It does not pretend to be offline and answer anyway.

### The wider cloud toolset

The hosted agent has more tools than the three the laptop uses. In the agent's
Playground in the Foundry portal you can ask it to retrieve the pump's asset
record and work orders, look at its vibration trend, run a deeper diagnosis
through the model router, and check part availability. It can also create
synthetic part orders and schedules. These write rows to your demo tables; they
are never real purchases or dispatches. Start with read-only questions while you
are checking a new project's roles and network access.

## 3. Traces recorded offline arrive after reconnecting

While offline, the local agent writes its traces to a cache on disk. After you
reconnect they are sent to Application Insights and show up in Foundry Control
Plane, under the laptop agent you registered in step 6 of the
[Azure setup](cloud-setup.md).

1. Run scenario 2 and ask at least one question while offline.
2. Reconnect and **leave the console running** so the cache can send. If you stop
   it first, nothing is sent until the next run.
3. In the Foundry portal, open your project, then Agents, then
   `contoso-field-agent-local`, then Traces.

**You should see** the offline turns appear there. On the stage machine this took
one to three minutes after reconnecting; yours may differ.

Recorded, stored, sent and visible in the portal are four different things.
"Sent" means the service accepted the record; it does not prove you can see it
yet. Check the portal yourself before you say the traces arrived. Each run prints
a folder under `.runtime\evidence` holding the list of recorded spans and what
was sent. No connection string is written there.

To repeat the check five times from a cold start:

```powershell
& $py scripts\demo.py local qualify --environment gtc-demo --snapshot .runtime\cloud-snapshot
& $py scripts\demo.py local qualify --environment gtc-demo --snapshot .runtime\cloud-snapshot --run
```

The first command only checks that everything is ready, while online. The second
waits for **you** to disconnect, starts the local model fresh five times, then
tells you when to reconnect. Leave it running through the reconnect, and look for
a new trace in the portal. Passing the automated answer check is not the same as
confirming the traces in the portal; that part is yours.

## 4. Speaking the question

Speech is transcribed on the laptop by `whisper-small` (catalog variant
`openai-whisper-small-generic-cpu:4`, 438 MB). Nothing is sent to a cloud speech
service. The agent does not speak its answers.

```powershell
& $py scripts\demo.py local models --prepare --voice --accept-model-terms
& $py scripts\demo.py local run --voice
```

1. Hold the record button, or focus it and hold Space.
2. Wait for **Recording**, speak, then release.
3. Read the transcript. Click **Ask** if it is right.

**You should see** your words appear as text after you release, not while you
speak. The text is sent to the agent exactly as transcribed. If you edit it, it
is treated as an ordinary typed question.

Good to know:

- Recording stops at 30 seconds. The audio stays in `.runtime\audio` on this
  machine.
- The microphone opens only when you press record. Add
  `--microphone-device <index>` to choose a device; your settings are never
  changed for you.

To test speech without a microphone, generate a spoken version of the pump
question and run the scripted check:

```powershell
& $py scripts\demo.py local voice-fixture
& $py scripts\demo.py local voice-qualify --environment gtc-demo --snapshot .runtime\cloud-snapshot
& $py scripts\demo.py local voice-qualify --environment gtc-demo --snapshot .runtime\cloud-snapshot --run
```

The `--run` step waits for you to disconnect, loads the speech and chat models
together, and runs the generated recording five times. It then serves the page
so you can do one real microphone turn yourself. Leave that transcript unedited,
reconnect while the console is still running, then press Ctrl+C once and wait.
If the same failure happens three times, stop and keep the output instead of
restarting.

## 5. Scoring cloud and laptop on the same questions

Close the interactive console first. Your project needs the hosted agent and the
`gpt-5.4-mini` deployment, which acts as the judge.

```powershell
& $py scripts\demo.py evaluate --environment gtc-demo --snapshot .runtime\cloud-snapshot --check-only
& $py scripts\demo.py evaluate --environment gtc-demo --snapshot .runtime\cloud-snapshot --run
```

`--check-only` confirms access, the judge, the agent and the tool definitions. It
asks no questions and costs nothing. `--run` **costs money**: it asks all 15
questions of each runtime through the real page, then grades every answer with
four built-in Foundry evaluators (tool call accuracy, task adherence, relevance and
groundedness), which is 120 grading decisions. It runs one question at a time and
pauses for a minute between the two runtimes. Edge must be installed.

**You should see** a table with every question, both runtimes, each criterion's
result, the citations and the response times, plus links to your own evaluation
runs in Foundry.

Good to know:

- The questions and the pass rules are fixed before you run. Do not edit the
  questions, prompts or thresholds after seeing scores. If you want a different
  comparison, create a new dataset version instead.
- Every error and every failed or missing result stays in the table. The four
  criteria are not added up into a single accuracy figure.
- If a run stops part-way, keep the printed folder. `evaluate --resume <folder>`
  finishes the grading or rebuilds the table from the answers already captured.
  It never asks the questions again.
- No one else's answers or scores are shipped with this repository.

## Stopping cleanly

Reconnect while the console is still running. Press Ctrl+C **once**, leave the
terminal open, and wait for the prompt to return. The console stops only the
processes it started. Do not end other Python or model processes by hand, or
close other applications, to get past a memory check.
