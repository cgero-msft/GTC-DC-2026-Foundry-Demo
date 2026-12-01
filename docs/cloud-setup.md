# Azure setup: build the cloud half in your subscription

This guide creates the Azure side of the demo in your own subscription: a
Microsoft Foundry project, the model deployments, the data and manuals, the tool
services and the hosted agent. Finish the README's Python setup first, and run
everything from the repository root.

> **Status.** These are the steps the demo's Azure side was built with, adapted
> so they no longer depend on the original machine. They have **not yet been run
> end to end in a fresh subscription from this repository**. Expect to
> troubleshoot, and read each plan before you apply it.

**How the commands work.** Every `cloud` command prints a plan and changes
nothing. Adding `--apply` is what makes changes. Apply a step only when its plan
shows no blockers.

## Products this guide sets up

The [architecture slide](images/architecture.png) uses product names. This table
says what each one is in your subscription and which step creates it.

| Name on the slide | What it is here | Step |
| --- | --- | --- |
| Azure | One resource group, `rg-<environment>`, in West US 3. | 2 |
| Foundry Hosted Agent | `contoso-field-agent`: the agent code in `src`, running in Foundry Agent Service inside your Microsoft Foundry project. | 5 |
| Agent Framework | Microsoft Agent Framework, the Python library both the hosted agent and the laptop agent are written with. The README's Python setup installs it. | README |
| Entra Agent ID | The Microsoft Entra identity that Foundry creates for the hosted agent. The agent calls models and tools as that identity, not as you. You do not create it. | 5 |
| Foundry Toolbox (MCP) | One MCP endpoint in the Foundry project. Behind it are three MCP tool services on Azure Container Apps and the knowledge base. Their image is in Azure Container Registry, their key in Azure Key Vault and their data in Azure Table Storage. | 4 |
| Foundry IQ | An Azure AI Search knowledge base and knowledge source over the three manuals, which are stored in Azure Blob Storage. | 3 |
| Model Router | The `model-router` deployment in the Foundry project. | 3 |
| Nemotron 3 Ultra, NVFP4, Fireworks on Foundry | The `nemotron-3-ultra` deployment: NVIDIA's model in its NVFP4 build, catalog name `FW-Nemotron-3-Ultra-NVFP4`, served by Fireworks on Foundry. | 3 |
| Application Insights | The Application Insights resource (part of Azure Monitor) connected to the Foundry project, with its Log Analytics workspace. Traces from both agents are stored here. | 2 and 6 |
| Foundry Control Plane | The part of the Foundry portal that lists your agents and shows their traces. The laptop agent is registered there as an external agent. | 6 |
| Foundry Evaluations | Evaluation runs in the Foundry project, graded by the `gpt-5.4-mini` deployment. | [Walkthrough](demo-walkthrough.md), scenario 5 |
| Local Agent, Local Tools, Cached Data | `contoso-field-agent-local` on the laptop, its three read-only tools, and the snapshot copied from your cloud data. | 7 |
| Qwen 2.5 7B, Foundry Local, WebGPU, RTX Spark | The model `qwen2.5-7b-instruct-generic-gpu:4`, run on the laptop by Foundry Local through its WebGPU execution provider on an NVIDIA GPU. The session used a Surface Laptop Ultra with an NVIDIA RTX Spark GPU. | 7 |

Microsoft renames things. Its own overview page now calls Foundry Control Plane
"Foundry governance", and in the portal it is the **Manage** area. If a name
here does not match what you see, the linked Microsoft pages are the authority.

## Before you start

**Access to arrange first.** These can take time to obtain, and the scripts
cannot grant them:

- An Azure subscription where you can create a resource group, Microsoft
  Foundry, Azure AI Search, Azure Storage, Azure Key Vault, Azure Container
  Registry, a virtual network and Azure Container Apps, **and assign roles**.
  Contributor alone may not be allowed to assign roles.
- Foundry hosted agents (Foundry Agent Service) in West US 3. Microsoft
  documents the service as generally available. The Python hosting package this
  demo pins, `agent-framework-foundry-hosting`, is a prerelease.
- Fireworks on Foundry, which serves the two NVIDIA Nemotron models. It has to
  be turned on once per subscription by a subscription Owner or Contributor: in
  the Azure portal, open the subscription's **Preview features**, read the
  terms, and register `Fireworks.EnableDeploy`. The setup checks that
  `Microsoft.CognitiveServices/Fireworks.EnableDeploy` shows as Registered,
  which can take up to 30 minutes.
- Quota in West US 3 for the five deployments in `config\models.json`.

Accept any model or provider terms yourself, through the normal Azure process.
The scripts never accept terms or register providers or features for you. If
quota or access is missing, the step stops; it does not swap in another model.

**Tools.** Azure CLI, PowerShell 7, and the Azure Developer CLI (azd) with its
Foundry agents extension, `azure.ai.agents`. `azure.yaml` sets the minimum
versions: azd 1.37.0 and extension 1.0.0-beta.22. Install them from the official
instructions; the Python setup does not install system tools.

**Cost.** The resources are billed for as long as the resource group exists,
whether or not the page is open: about $4 a day idle at West US 3 list prices on
30 November 2026, before model usage and logging. See the breakdown in
[Architecture and operations](architecture-operations.md). The tools plan in
step 4 prints a live estimate for the tool services; it is not a total bill or
a spending cap. No GPU service is created in Azure.

References: [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli),
[azd](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd),
[hosted agents](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents),
[Fireworks on Foundry](https://learn.microsoft.com/azure/foundry/how-to/fireworks/enable-fireworks-models),
[Foundry Toolbox](https://learn.microsoft.com/azure/foundry/agents/concepts/toolbox-overview),
[Foundry IQ](https://learn.microsoft.com/azure/foundry/agents/how-to/foundry-iq-connect),
[agent identity](https://learn.microsoft.com/azure/foundry/agents/concepts/agent-identity),
[model deployment](https://learn.microsoft.com/azure/ai-foundry/how-to/deploy-models-openai).

## 1. Sign in and choose where to deploy

Sign in yourself. The scripts never sign you in or switch identity.

```powershell
az login
azd auth login
$subscription = Read-Host 'Your target subscription ID'
az account set --subscription $subscription
$principal = az ad signed-in-user show --query id --output tsv
$clientIp = Read-Host 'Your approved public IPv4 for Storage preparation access'
$py = Join-Path $PWD '.runtime\venv\Scripts\python.exe'

& $py scripts\demo.py cloud configure --environment gtc-demo --subscription $subscription --principal $principal --client-ip $clientIp --location westus3
```

Check the printed scope and the network prefixes for clashes with networks you
already use. After confirming the same values:

```powershell
& $py scripts\demo.py cloud configure --environment gtc-demo --subscription $subscription --principal $principal --client-ip $clientIp --location westus3 --apply
```

This creates an azd environment called `gtc-demo` and stores non-secret settings
under `.azure`, which Git ignores.

Good to know:

- `$principal` is your **object ID**, not a client or application ID.
- Your public IPv4 address becomes a single-address exception in the Storage
  firewall so you can load data. Use your real address. Do not open Storage to
  all networks to get past an access error. On a corporate network or proxy you
  may need your network administrator's approved route.
- Pass `--vnet-prefix` and `--apps-subnet-prefix` if the default address ranges
  clash with yours.
- Never copy `.azure` from another machine, and never paste the output of
  `azd env get-values` into a public issue or report.

## 2. Create the foundation

```powershell
& $py scripts\demo.py cloud platform --environment gtc-demo
# Review the preview, the resource group, the permissions and the costs first:
& $py scripts\demo.py cloud platform --environment gtc-demo --apply
```

This creates, in a resource group named `rg-<environment>`: the Microsoft
Foundry account and its project, named `field`; a Log Analytics workspace and
Application Insights; an Azure Storage account; Azure AI Search; Azure Container
Registry; a managed identity for the tools; Azure Key Vault; and the virtual
network and Azure Container Apps environment the tool services run in. Names
get a unique suffix. The outputs are resource IDs and endpoints, never keys.

Good to know:

- Storage denies network access by default. Only the tools' subnet, trusted
  Azure services and your own address are allowed. Key Vault uses role-based
  access, and Storage account keys are disabled.
- If the command times out on your side, the Azure deployment is still running.
  Look at it in the portal before retrying, and never start a second one in
  parallel. Once it has succeeded, refresh the azd environment with azd's own
  refresh command.
- New role assignments can take a few minutes to take effect. An access-denied
  error right after this step is often that.

## 3. Deploy the models, the data and the manuals

```powershell
& $py scripts\demo.py cloud models --environment gtc-demo
& $py scripts\demo.py cloud models --environment gtc-demo --apply
& $py scripts\demo.py cloud seed --environment gtc-demo
& $py scripts\demo.py cloud seed --environment gtc-demo --apply
& $py scripts\demo.py cloud knowledge --environment gtc-demo
& $py scripts\demo.py cloud knowledge --environment gtc-demo --apply
```

- **models** deploys the five entries in `config\models.json` to your Foundry
  project: NVIDIA Nemotron 3 Ultra and Nemotron Lightning, both served by
  Fireworks on Foundry; a model router; GPT-5.4 mini, used as the evaluation
  judge; and the embedding model `text-embedding-3-large`. It checks the exact
  catalog versions, the feature registration and your quota first.
- **seed** loads the eight synthetic tables from `data\seed`. It validates every
  file before writing and only adds or updates its own rows.
- **knowledge** uploads the three synthetic manuals to Azure Blob Storage, sets
  up the Azure AI Search knowledge source and knowledge base, connects them to
  the Foundry project, and waits for indexing to finish. This is the box the
  slide calls Foundry IQ.

Good to know:

- A clean models plan does not prove that every provider agreement has been
  accepted. If a deployment is refused, sort out onboarding in Azure first.
- The model step never buys hourly GPU capacity and never accepts a replacement
  model.

## 4. Deploy the tool services and the Toolbox

```powershell
& $py scripts\demo.py cloud tools --environment gtc-demo
```

Read the plan: the network and authentication checks, the build inputs, the CPU
size, the price estimate and the `plan_id`. Then paste that exact, current ID:

```powershell
$planId = Read-Host 'Reviewed tools plan_id'
& $py scripts\demo.py cloud tools --environment gtc-demo --apply --approved-plan $planId
& $py scripts\demo.py cloud toolbox --environment gtc-demo
& $py scripts\demo.py cloud toolbox --environment gtc-demo --apply
```

This builds one container image in your Azure Container Registry and runs it
as three small MCP tool services on Azure Container Apps: work orders and
diagnosis, parts and stock, and scheduling. It then creates the Foundry Toolbox,
one MCP endpoint in your Foundry project through which the hosted agent reaches
those three services and the knowledge base.

Good to know:

- The image is built in Azure, so you do not need Docker. Only a fixed list of
  files is sent to the build, never your whole folder. Do not replace this with
  a broad `az acr build` that would include `.azure`.
- Each service requires an API key. The key is generated in memory and stored
  in your Azure Key Vault. It is never written to a local file, passed on a command
  line or printed. There is no unauthenticated fallback and no automatic key
  rotation.
- Scheduling runs on CPU with OR-Tools. The parts service can create synthetic
  orders; these are rows in your demo tables, not purchases.
- Each service keeps one replica warm, which is what the idle cost pays for.

## 5. Deploy the hosted agent

```powershell
& $py scripts\demo.py cloud hosted --environment gtc-demo
& $py scripts\demo.py cloud hosted --environment gtc-demo --apply
& $py scripts\demo.py cloud verify --environment gtc-demo --diagnosis
```

This packages the agent code, which is written with Microsoft Agent Framework,
and deploys it with azd as a hosted agent in Foundry Agent Service, wired to
Nemotron 3 Ultra, the model router and your Toolbox. Foundry gives the hosted
agent its own Microsoft Entra identity (Microsoft Entra Agent ID). The agent
calls models and tools as that identity, not as you.

`cloud verify` reads settings only. It does not prove that the agent can answer.
**Test it yourself:** ask a read-only question in the agent's Playground in the
Foundry portal, and check that real tool results come back.

If you get a 401 or 403: azd's standard flow should give the hosted agent's
identity the permissions it needs, but that has not been confirmed in a fresh
subscription.
Note the exact missing action, scope and request ID, and take them to your
administrator. Do not grant Contributor broadly, switch identity or turn off
authentication to get a test to pass. This kit has no verified extra role
command to offer.

## 6. Let the laptop's traces show up in Foundry

Two things have to be in place, and no command in this repository does either.

**Allow the upload.** The laptop sends its traces to Application Insights signed
in as **you**, and that needs the Monitoring Metrics Publisher role on the
Application Insights resource. The templates in this repository do not assign
it. On the stage deployment, uploads were refused with HTTP 403 and no traces
arrived until this role was added.

```powershell
$appInsights = az resource list --resource-group rg-gtc-demo --resource-type Microsoft.Insights/components --query "[0].id" --output tsv
az role assignment create --assignee-object-id $principal --assignee-principal-type User --role "Monitoring Metrics Publisher" --scope $appInsights
```

Check that `$appInsights` holds one resource ID inside your own resource group
before running the second command. The role can take a few minutes to apply.

**Register the laptop agent.** Foundry Control Plane shows traces under an agent
only if that agent is registered in the project. The hosted agent is registered
when you deploy it. The laptop agent runs outside Foundry, so register it once
as an external agent. In the Foundry portal:

1. Open your project and select **Build** > **Agents** > **New agent** >
   **Link external agent**.
2. Enter `contoso-field-agent-local` as the agent name and again as the OTel
   agent ID.
3. Select **Register**.

The name must match exactly, because it is the ID the laptop writes on every
trace. Until the agent is registered, its traces still arrive in Application
Insights, but the portal has no agent to show them under. Registering stores a
name only: Foundry does not host or call the laptop agent. Menu names in the
portal change; Microsoft's current steps are in
[Register external agents](https://learn.microsoft.com/azure/foundry/agents/how-to/register-external-agent).

## 7. Copy the data to the laptop and start the demo

```powershell
& $py scripts\demo.py local prepare --source cloud --environment gtc-demo --snapshot .runtime\cloud-snapshot
& $py scripts\demo.py local models --prepare --accept-model-terms
& $py scripts\demo.py local run --environment gtc-demo --snapshot .runtime\cloud-snapshot --auto-switch
```

Open http://127.0.0.1:8765/floor and follow the
[walkthrough](demo-walkthrough.md) for the disconnect and reconnect.

The first command copies your cloud tables and manuals into a local snapshot
that is never modified afterwards. The second downloads the local model, Qwen
2.5 7B, through Foundry Local, unless it is already on the machine. Use the same `--snapshot` path on every later
command. If you ran the local quickstart, its fixture snapshot is kept
separately and is not overwritten. The local model is downloaded while online
and loaded before the network drops; nothing is signed in to or downloaded at
the moment of switching.

## If something stops

- Run the subcommand with `--help` and read the printed diagnostics.
- Model quota, provider terms, preview access, missing roles and blocked
  networks are for you or your administrator to resolve. The scripts stop
  rather than work around them.
- If it is unclear whether a write succeeded, check in the portal before
  running it again.
- After three failures of the same kind, stop and keep the output. Repeating
  the step will not help.

## Clean up

Closing the page or the terminal does not stop Azure billing. When you are
finished, check the subscription and the name of the resource group this
environment created, then delete **that resource group** in the Azure portal.
That removes the billable resources, including the model deployments and tool
services. See [Architecture and operations](architecture-operations.md) for
what soft-delete keeps, and [SECURITY.md](../SECURITY.md) before sharing changes.
