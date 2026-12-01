# GTC-DC 2026 Foundry Demo

A field-service assistant that keeps working when the network drops. Online, a
Microsoft Foundry hosted agent answers. Offline, a model running on the laptop
through Foundry Local answers the same question from cached data. When the
network returns, the traces recorded offline are sent to your Foundry project.

This repository is the source for the demo shown at GTC-DC 2026, packaged so you
can build your own copy. Everything in it is synthetic: Contoso, the equipment,
the work orders, the parts and the manuals. **Do not use the manuals on real
equipment.** The scenario date is fixed at 2026-11-18.

## Status: read this first

This is a snapshot taken on 30 November 2026, not a maintained product.

- **Run on one machine.** The demo was built and shown on a Windows on Arm
  laptop with an NVIDIA RTX GPU. The automated tests also pass on a hosted x64
  Windows runner, but the demo itself has not been run on an x64 PC. Nothing in
  the local setup blocks x64; nobody has tried it yet.
- **Not yet re-run from this packaged copy.** The automated tests and the data
  preparation pass from this source. A real model run, a fresh Azure deployment
  and a real disconnect have not been repeated from it. Expect to troubleshoot,
  most of all on the Azure steps. [Validation](docs/validation.md) lists exactly
  what was and was not checked.
- **Preview dependencies.** Several packages and Azure features are preview
  releases, pinned to the versions that worked on that date. They will drift.

## What you will see

1. Open one browser page, `http://127.0.0.1:8765/floor`.
2. Ask: **"Pump 3 is throwing fault E42. What's the procedure, and do we have the
   seal kit on the truck?"**
3. The agent calls real tools and shows the manual procedure, the part and the
   stock, with the model and route that produced the answer.
4. Disconnect the network and ask again. The local model answers on the laptop.
5. Reconnect. The traces stored while offline are sent, and appear in your
   Foundry project under the local agent's Traces.

Optional extras: speak the question with push-to-talk (transcribed on the
laptop), and score cloud and laptop on the same 15 questions with Foundry
evaluations.

```mermaid
flowchart LR
  Page["Browser page on the laptop"] --> Route{"Network up?"}
  Route -->|Online| Cloud["Foundry hosted agent, Nemotron 3 Ultra"]
  Cloud --> Toolbox["Foundry Toolbox: work orders, parts, scheduling, manuals"]
  Route -->|Offline| Local["Foundry Local on the laptop, Qwen 2.5 7B on the GPU"]
  Local --> LocalTools["Three read-only tools over cached data and manuals"]
  Cloud --> Traces["Application Insights and Foundry traces"]
  Local -. "stored offline, sent on reconnect" .-> Traces
```

## Choose a starting point

| Goal | What you need | Start here |
| --- | --- | --- |
| Try the local agent | A Windows PC with an NVIDIA GPU. No Azure account. | Local quickstart below |
| Build the full cloud and local demo | The above, plus your own Azure subscription with preview access | [Azure setup](docs/cloud-setup.md) |
| Run the disconnect, trace, speech and evaluation scenarios | The full demo | [Demo walkthrough](docs/demo-walkthrough.md) |
| Understand the resources, identity and costs | Nothing | [Architecture and operations](docs/architecture-operations.md) |

## What you need

**For the local agent**

- Windows and native CPython **3.13**.
- An NVIDIA GPU for which the Foundry Local catalog offers the
  `WebGPUExecutionProvider` and the exact model `qwen2.5-7b-instruct-generic-gpu:4`.
  `nvidia-smi.exe` must be on the path; the memory protections read it.
- Several GB of free disk for Python environments and model files. Check the
  catalog size before downloading.
- Internet while you install and download. None is needed afterwards.

See the official [Foundry Local prerequisites](https://learn.microsoft.com/azure/foundry-local/get-started)
for supported operating systems and runtimes.

**For the full demo, also**

- Azure CLI, PowerShell 7, and the Azure Developer CLI with the agent extension
  at the versions named in `azure.yaml`.
- Your own Azure subscription where you can create resources and assign roles.
- Access you may have to request: Foundry hosted agents (preview), the
  Fireworks-hosted Nemotron models, and quota for the five model deployments in
  `config/models.json`. The setup does not substitute other models.
- Edge for the page and the evaluation capture. A microphone only for speech.
  Node.js only for the UI tests.

**What it costs.** The local agent costs nothing to run. The Azure half is
billed while its resource group exists: about **$4 a day** when idle, at West
US 3 list prices on 30 November 2026, before model usage and logging. The
breakdown is in [Architecture and operations](docs/architecture-operations.md).
Delete the resource group when you are done.

## Local quickstart

Clone into a **short path**, such as `C:\src\gtc-demo`, to stay inside Windows
path-length limits. Work in the repository root, in ordinary PowerShell, with
Python 3.13 already installed:

```powershell
py -3.13 scripts\demo.py setup --install
$py = Join-Path $PWD '.runtime\venv\Scripts\python.exe'
& $py scripts\demo.py doctor
& $py scripts\demo.py local prepare --source fixtures
& $py scripts\demo.py local models
# Read the official catalog model terms before the explicit download:
& $py scripts\demo.py local models --prepare --accept-model-terms
& $py scripts\demo.py local run
```

What each step does:

| Command | What it does |
| --- | --- |
| `setup --install` | Creates two Python environments under `.runtime`. Nothing else is installed. |
| `doctor` | Reports what is present. It signs in to nothing and downloads nothing. |
| `local prepare --source fixtures` | Builds the local data and manuals from the synthetic files in `data`. |
| `local models` | Lists the model and execution providers the catalog offers your machine. |
| `local models --prepare --accept-model-terms` | Downloads the model. This is the large download. |
| `local run` | Starts the page and the local model. |

Then open **http://127.0.0.1:8765/floor**, click the Pump 3 / E42 button and
click Ask. The page is served by Python, so use the URL rather than opening the
HTML file. Stop with Ctrl+C once and wait for cleanup to finish.

The local agent uses three read-only tools: `search_manuals`, `find_part` and
`check_stock`. It never falls back to a cloud model or downloads a model on its
own. To protect the machine it stops its own model if system commit passes 95%
or free dedicated GPU memory drops below 1 GiB. It does not change drivers, the
page file, GPU allocation or any other system setting.

## Full cloud and local demo

Complete [Azure setup](docs/cloud-setup.md) first. Then copy your cloud data to
the laptop and start the page with automatic switching:

```powershell
& $py scripts\demo.py local prepare --source cloud --environment gtc-demo --snapshot .runtime\cloud-snapshot
& $py scripts\demo.py local run --environment gtc-demo --snapshot .runtime\cloud-snapshot --auto-switch
```

With `--auto-switch` the page follows the network: cloud when online, the
preloaded local model when offline. A cloud turn that fails mid-answer is shown
as failed; it is never silently asked again. Automatic switching, speech and
evaluations are all off unless you turn them on. The
[walkthrough](docs/demo-walkthrough.md) covers each scenario.

The fixture data from the quickstart is kept separately and is labelled as
fixtures, not as a cloud snapshot.

## Repository layout

| Path | Contents |
| --- | --- |
| `scripts\demo.py` | The supported entry point. Run it with `--help`. |
| `src` | The agent, the page, the local tools and the authenticated MCP tool services. |
| `infra` | Bicep for the Azure resources, scoped to your own resource group. |
| `data` | Synthetic CSVs and manuals. |
| `evals` | The frozen 15-question comparison set. No captured answers or scores are included. |
| `tests` | Unit tests with injected dependencies. No Azure sign-in is needed. |
| `requirements` | Version pins captured from the tested Python 3.13 environments. |

Runtime state goes under `.runtime`, and azd keeps non-secret deployment
settings under `.azure`. Both are ignored by Git; do not publish either, and do
not copy them from another machine. Tool keys live in your Azure Key Vault and
are read into memory, never written to a local file. See [SECURITY.md](SECURITY.md).

## Before sharing changes

```powershell
& $py scripts\demo.py verify
& $py -m pytest -q
& $py -m ruff check .
node --test tests\local_runtime\test_console_floor_ui.cjs
```

## License

The source is MIT licensed. Microsoft, NVIDIA and Foundry names remain their
owners' trademarks. Model, Azure service and third-party package licenses are
separate. Availability, latency and quotas depend on **your** subscription and
hardware; a result on the stage machine does not carry over.
