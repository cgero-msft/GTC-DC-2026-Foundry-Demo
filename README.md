# GTC-DC 2026 Foundry Demo

A field-service assistant that keeps working when the network drops. Online, a
Microsoft Foundry hosted agent answers. Offline, a model running on the laptop
through Foundry Local answers the same question from cached data. When the
network returns, the traces recorded offline are sent to your Foundry project.

This repository is the source for the demo shown at GTC-DC 2026, packaged so you
can build your own copy. Everything in it is synthetic: Contoso, the equipment,
the work orders, the parts and the manuals.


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

## Architecture

![Architecture slide, Hybrid Intelligence. A technician asks an Agent Framework app. Online, it uses a Foundry hosted agent in Azure with Foundry Toolbox, Foundry IQ, a model router and Nemotron 3 Ultra. Offline, it uses a local agent on the laptop with local tools, cached data and Qwen 2.5 7B on Foundry Local. Traces from both reach Application Insights.](docs/images/architecture.png)

This is the architecture slide from the session. Online, the request goes to the
hosted agent in Azure. Offline, it goes to the local agent on the laptop. Traces
from both end up in the same Foundry project. The resources behind each box, and
how they are secured, are in [Architecture and operations](docs/architecture-operations.md).

## Choose a starting point

| Goal | What you need | Start here |
| --- | --- | --- |
| Try the local agent | A Windows PC with an NVIDIA GPU. No Azure account. | Local quickstart below |
| Build the full cloud and local demo | The above, plus your own Azure subscription and model access | [Azure setup](docs/cloud-setup.md) |
| Run the disconnect, trace, speech and evaluation scenarios | The full demo | [Demo walkthrough](docs/demo-walkthrough.md) |
| Understand the resources, identity and costs | Nothing | [Architecture and operations](docs/architecture-operations.md) |

## What you need to bring

The repository supplies the code, the synthetic data and the setup commands.
You bring the hardware, the accounts and the access below.

**To run the local agent**

| You bring | Details |
| --- | --- |
| A Windows PC with an NVIDIA GPU | The Foundry Local catalog must offer your machine the `WebGPUExecutionProvider` and the exact model `qwen2.5-7b-instruct-generic-gpu:4`. The session ran on a Surface Laptop Ultra with an NVIDIA RTX Spark GPU. |
| The NVIDIA driver | `nvidia-smi.exe` must be on the path; the memory protections read it. |
| Python 3.13 | Native CPython for Windows, already installed. `setup --install` then adds the Foundry Local SDK, Microsoft Agent Framework and the other packages. There is no separate Foundry Local installer to run. |
| Git | To clone the repository into a short path. |
| Free disk space | Several GB for the Python environments and the model files. Check the catalog size before downloading. |
| An internet connection | For the install and the model download. None is needed afterwards. |
| Microsoft Edge | To open the page. The evaluation run also drives Edge. |

See the official [Foundry Local prerequisites](https://learn.microsoft.com/azure/foundry-local/get-started)
for supported operating systems and runtimes.

**To build the full cloud and local demo, also**

| You bring | Details |
| --- | --- |
| An Azure account with an active subscription | One you are allowed to spend on. See the cost below. |
| Permission to create resources and assign roles | Owner on the subscription, or Contributor together with a role that can assign roles. Contributor alone cannot assign roles. |
| Fireworks on Foundry turned on for the subscription | It serves the NVIDIA Nemotron models. A subscription Owner or Contributor reads the terms and registers the `Fireworks.EnableDeploy` feature once. |
| Model quota in West US 3 | For the five deployments in `config/models.json`: Nemotron 3 Ultra, Nemotron Lightning, the model router, GPT-5.4 mini and text-embedding-3-large. The setup does not substitute other models. |
| Foundry hosted agents in West US 3 | The cloud agent runs in Foundry Agent Service. Check that your subscription can create hosted agents in that region. |
| Azure CLI, PowerShell 7 and the Azure Developer CLI (azd) | azd 1.37.0 or later, with its `azure.ai.agents` extension at 1.0.0-beta.22 or later. `azure.yaml` sets these minimums. |
| Your public IPv4 address | It is added to the Azure Storage firewall so you can load the data. On a corporate network, ask which address or route is approved. |
| A network connection you can drop | Ethernet you can unplug or Wi-Fi you can turn off, for the offline part. |
| A microphone (optional) | Only for speech. |
| Node.js (optional) | Only for the UI tests. |

You do **not** need Docker, a GPU in Azure, or an NVIDIA account or API key.
[Azure setup](docs/cloud-setup.md) explains each item and maps every product
name on the slide to the step that creates it.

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
