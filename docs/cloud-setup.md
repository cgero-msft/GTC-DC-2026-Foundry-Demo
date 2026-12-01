# Azure setup: build the cloud half in your subscription

This guide creates the Azure side of the demo in your own subscription: a
Foundry project, the model deployments, the data and manuals, the tool services
and the hosted agent. Finish the README's Python setup first, and run everything
from the repository root.

> **Status.** These are the steps the demo's Azure side was built with, adapted
> so they no longer depend on the original machine. They have **not yet been run
> end to end in a fresh subscription from this repository**. Expect to
> troubleshoot, and read each plan before you apply it.

**How the commands work.** Every `cloud` command prints a plan and changes
nothing. Adding `--apply` is what makes changes. Apply a step only when its plan
shows no blockers.

## Before you start

**Access to arrange first.** These can take time to obtain, and the scripts
cannot grant them:

- A subscription where you can create resource groups, Foundry, Search, Storage,
  Key Vault, a container registry, a virtual network and Container Apps, **and
  assign roles**. Contributor alone may not be allowed to assign roles.
- Foundry hosted agents, which are in preview.
- The Fireworks-hosted Nemotron models. These can need Marketplace or Foundry
  onboarding, and the `Microsoft.CognitiveServices/Fireworks.EnableDeploy`
  feature must show as Registered.
- Quota in West US 3 for the five deployments in `config\models.json`.

Accept any model or provider terms yourself, through the normal Azure process.
The scripts never accept terms or register providers or features for you. If
quota or access is missing, the step stops; it does not swap in another model.

**Tools.** Azure CLI, PowerShell 7, and the Azure Developer CLI with the agent
extension, at the versions in `azure.yaml`. Install them from the official
instructions; the Python setup does not install system tools.

**Cost.** The resources are billed for as long as the resource group exists,
whether or not the page is open: about $4 a day idle at West US 3 list prices on
30 November 2026, before model usage and logging. See the breakdown in
[Architecture and operations](architecture-operations.md). The tools plan in
step 5 prints a live estimate for the tool services; it is not a total bill or
a spending cap. No GPU service is created in Azure.

References: [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli),
[azd](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd),
[hosted agents](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents),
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

This creates, in a resource group named `rg-<environment>`: the Foundry account
and project, logging, Storage, Search, a container registry, a managed identity
for the tools, a Key Vault and the network the tool services run in. Names get a
unique suffix. The outputs are resource IDs and endpoints, never keys.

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

- **models** deploys the five entries in `config\models.json`: Nemotron 3 Ultra,
  Nemotron Lightning, a model router, GPT-5.4 mini (used as the evaluation
  judge) and an embedding model. It checks the exact catalog versions, the
  feature registration and your quota first.
- **seed** loads the eight synthetic tables from `data\seed`. It validates every
  file before writing and only adds or updates its own rows.
- **knowledge** uploads the three synthetic manuals, sets up the Search
  knowledge source and knowledge base, connects them to Foundry, and waits for
  indexing to finish.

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

This builds one container image in your registry and runs it as three small
tool services: work orders and diagnosis, parts and stock, and scheduling. It
then creates the Foundry Toolbox that the hosted agent calls them through.

Good to know:

- The image is built in Azure, so you do not need Docker. Only a fixed list of
  files is sent to the build, never your whole folder. Do not replace this with
  a broad `az acr build` that would include `.azure`.
- Each service requires an API key. The key is generated in memory and stored
  in your Key Vault. It is never written to a local file, passed on a command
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

This packages the agent code and deploys it with azd as a Foundry hosted agent,
wired to the cloud model, the router and your Toolbox.

`cloud verify` reads settings only. It does not prove that the agent can answer.
**Test it yourself:** ask a read-only question in the agent's Playground in the
Foundry portal, and check that real tool results come back.

If you get a 401 or 403: azd's standard flow should give the hosted agent the
permissions it needs, but that has not been confirmed in a fresh subscription.
Note the exact missing action, scope and request ID, and take them to your
administrator. Do not grant Contributor broadly, switch identity or turn off
authentication to get a test to pass. This kit has no verified extra role
command to offer.

## 6. Allow trace upload from the laptop

The laptop sends its traces to Application Insights signed in as **you**, and
that needs the Monitoring Metrics Publisher role on the Application Insights
resource. The templates in this repository do not assign it. On the stage
deployment, uploads were refused with HTTP 403 and no traces arrived until this
role was added.

```powershell
$appInsights = az resource list --resource-group rg-gtc-demo --resource-type Microsoft.Insights/components --query "[0].id" --output tsv
az role assignment create --assignee-object-id $principal --assignee-principal-type User --role "Monitoring Metrics Publisher" --scope $appInsights
```

Check that `$appInsights` holds one resource ID inside your own resource group
before running the second command. The role can take a few minutes to apply.

## 7. Copy the data to the laptop and start the demo

```powershell
& $py scripts\demo.py local prepare --source cloud --environment gtc-demo --snapshot .runtime\cloud-snapshot
& $py scripts\demo.py local models --prepare --accept-model-terms
& $py scripts\demo.py local run --environment gtc-demo --snapshot .runtime\cloud-snapshot --auto-switch
```

Open http://127.0.0.1:8765/floor and follow the
[walkthrough](demo-walkthrough.md) for the disconnect and reconnect.

The first command copies your cloud tables and manuals into a local snapshot
that is never modified afterwards. Use the same `--snapshot` path on every later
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
