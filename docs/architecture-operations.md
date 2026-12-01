# Architecture and operations

This is the implemented cloud/offline field-service demo. It uses synthetic
equipment, work orders, parts, inventory, crews, travel and vibration data, plus
three synthetic equipment manuals. Azure resources belong to the attendee's
subscription. Local runtime state belongs to this clone; it has no dependency on
another workspace or the presenter's model cache, accounts or evidence folders.

```mermaid
flowchart LR
  Browser[Edge: loopback /floor] --> Router[Observed network router]
  Router -->|ONLINE| Hosted[Foundry hosted Agent Framework agent]
  Hosted --> Toolbox[Foundry Toolbox]
  Toolbox --> MCP[Authenticated MCP Container Apps]
  Toolbox --> Knowledge[Search knowledge base and source]
  Knowledge --> Manuals[Private synthetic manuals in Blob]
  MCP --> Tables[Entra-authenticated Azure Tables]
  MCP -->|deep_diagnosis| Models[Model router and cloud models]
  Router -->|OFFLINE| Local[Private Foundry Local SDK 2.5 worker]
  Local --> Native[Three native read-only tools]
  Native --> SQLite[Immutable local data and FTS manuals snapshot]
  PTT[Explicit server-side push-to-talk] --> ASR[Owned local Whisper-small CPU worker]
  ASR --> Preview[Exact transcript review]
  Preview -->|Ask| Router
  Local --> Cache[Real local span ledger and SDK cache]
  Cache -->|Reconnect| Insights[Application Insights / Foundry traces]
  Vault[Attendee Key Vault] -->|RAM-only MCP credential| Toolbox
```

## Cloud resources

| Resource | Purpose and ongoing cost considerations |
| --- | --- |
| Microsoft Foundry account (kind AIServices) and `field` project | Hosted agent in Foundry Agent Service, model deployments, Foundry Toolbox and project connections; preview/region availability and model terms apply |
| Five cloud deployments in `config/models.json` | NVIDIA Nemotron 3 Ultra (NVFP4) and Nemotron Lightning, both served by Fireworks on Foundry, quality model-router, GPT-5.4 mini judge and text-embedding-3-large; routing targets are explicitly pinned, not silently substituted |
| Azure AI Search Basic | Foundry IQ: synthetic manual knowledge source/base and cited retrieval; fixed recurring service charge plus applicable usage |
| Storage Standard LRS | Eight seeded tables, three mutable synthetic action/idempotency tables, private manuals container; Entra authentication, shared account keys disabled |
| Azure Container Registry Basic | Remote Linux/amd64 MCP image build and immutable digest; recurring registry/storage and build charges |
| VNet-integrated Consumption Azure Container Apps environment | Storage service-endpoint subnet for the three authenticated CPU MCP services; no GPU server is deployed |
| Three MCP Container Apps | Work orders/diagnosis, parts/stock/orders, and OR-Tools scheduling; warm minimum replicas incur idle charges |
| Tools managed identity and scoped RBAC | Table access, registry pull and work-orders model-calling/project state permissions without storage keys |
| Standard Azure Key Vault | MCP authentication key stored in Azure, read into setup process memory; no local key file or secret CLI argument |
| Log Analytics and Application Insights (Azure Monitor) | Hosted/local traces and runtime diagnostics, shown per agent in Foundry Control Plane; ingestion/retention charges apply |

### What it costs to leave running

At West US 3 list prices from the public Azure Retail Prices API on 30 November
2026, the resources that bill whether or not anyone is using the demo are:

| Resource | List price | Per day |
| --- | --- | --- |
| Azure AI Search, Basic, one unit | $0.101 per hour | about $2.42 |
| Three tool services, one warm replica each (0.5 vCPU and 1 GiB), idle | $0.000003 per vCPU-second and per GiB-second | about $1.17 |
| Container registry, Basic | $0.1666 per day | about $0.17 |
| **Total while idle** | | **about $3.76** |

That is roughly $115 a month if you forget to delete it. If the tool services
are busy all day the same replicas bill at the active rate, about $3.89 a day
instead of $1.17. Not included: model tokens, Application Insights and Log
Analytics ingestion, storage, Key Vault operations and image builds, which
depend on use, and any discounts or free grants on your subscription. Prices
change; check the links below.

These are real paid resources. A preview or compute estimate is not a spending
cap. Review `cloud ...` plans, current Azure pricing and your subscription budget
before every `--apply`. Models consume quota and incur token charges; evaluations
add 30 answer productions and up to 120 judge decisions. The demo does not accept
Marketplace/provider terms or increase quotas on your behalf. Resource and model
availability can differ between subscriptions even in the same region.

The known demo deployment region is **West US 3**. The preserved API/model pins
are checked rather than promising arbitrary regions or alternative models are
equivalent. A missing deployment/SKU, terms entitlement or role is a prerequisite
failure, not grounds to broaden your identity, disable authentication or substitute
a different answer source. See the Azure setup guide for the actual command order.

Current prices: [Foundry](https://azure.microsoft.com/pricing/details/ai-foundry/),
[AI Search](https://azure.microsoft.com/pricing/details/search/),
[Container Apps](https://azure.microsoft.com/pricing/details/container-apps/),
[ACR](https://azure.microsoft.com/pricing/details/container-registry/),
[Azure Monitor](https://azure.microsoft.com/pricing/details/monitor/).
Use the printed live plans and your subscription's rates, not a copied bill.

## Network and identity

The browser is loopback-only, with Host/Origin checks and no public tunnel. The
Foundry project and authenticated MCP front doors use HTTPS; the tools' Table
traffic uses the provisioned Storage service-endpoint subnet. Storage retains
default-deny network rules, plus your explicitly supplied developer public IPv4
for preparation. Managed identity does **not** bypass a Storage firewall. If your
developer IP changes, review/update that rule rather than opening Storage to all
networks. Search uses the configured trusted service/identity access path.

Azure CLI sign-in is performed by you. Setup verifies that the active enabled
subscription matches the selected azd environment and that ARM/service endpoints
remain inside its resource group. Tool identities use scoped RBAC; model/tool
calls do not fall back to another user, service principal, audience or API key.
The hosted agent runs with its own Microsoft Entra identity (Microsoft Entra
Agent ID), which Foundry creates, and the tool services run with their managed
identity. Neither uses your interactive identity.
The synthetic business rules and authentication remain separate from any UI
approval controls. An order in this demo is an Azure Table record, not a purchase.

Key Vault is used specifically so MCP keys are not appended to an azd `.env`.
The hosted Toolbox connection stores authentication server-side. The local
telemetry launcher resolves its Application Insights configuration into RAM.
Do not run authenticated operations with shell transcription or debug logging,
and do not copy `.azure` or `.runtime` to GitHub. See SECURITY.md.

## Local resources and protections

The main Python environment and an isolated SDK 2.5 environment are created only
after `setup --install`. Model/provider downloads are explicit online preparation.
The owned inference workers require cached exact model assets and do not download
or auto-restart a missing/unhealthy model during an offline demo.

The local chat path uses Qwen 2.5 7B generic WebGPU and three native read-only
tools. The speech path uses Whisper-small generic CPU in a separate owned worker.
The UI shows the actual speech/model/provider and exact final transcript. Audio
is retained locally for provenance, never uploaded to a cloud speech recognizer
or copied into a distributed evidence bundle. Voice output remains OFF.

Actual system commit is measured from Win32 GetPerformanceInfo; dedicated GPU
free memory is measured with the existing NVIDIA observer. A missing critical
measurement fails closed. Above 95% actual system commit or below 1 GiB dedicated
GPU free, only the owned model processes are stopped/unloaded. Windows available
RAM remains diagnostic, not a substitute commit counter or extra low-RAM gate.
No WMI/driver/page-file/GPU allocation, privacy or adapter settings are changed.

Snapshots are immutable, provenance-labelled data/manual bundles. Fixtures are
clearly labelled as fixtures. A cloud snapshot reads the attendee's own seeded
Tables/manuals; reads are sequential, not an atomic Azure transaction. A different
existing snapshot is preserved, not silently overwritten. Use a new
`--snapshot .runtime\another-snapshot` consistently across preparation/run/eval.

## Observability and evaluation integrity

The local trace ledger records the actual span identities. Real SDK persistence,
ingestion acceptance, exact query arrival and human portal visibility are
different proofs. Every final ledger span must arrive; known HTTP support spans
are not assigned a fictional model to make a counter match. Reading the portal
or querying an older cohort never proves a new run's arrival/timing.

The frozen 15-question comparison uses each actual displayed answer and actual
tool definitions/calls/results. Source citations, facts and must-include content
are checked separately from four Foundry builtins. The pre-score contract and
snapshot hashes are fixed before first scoring. All cases and non-passes remain
in the local table, including model disagreements and infrastructure errors.
No presenter's grades, trace IDs, portal receipts or machine qualifications ship.

## Cleanup and publishing

Stop your console once with Ctrl+C and wait for creation-bound process cleanup.
Leave the exporter alive through reconnection first if you need cache replay.
Keep recordings/captures private. Removing this local clone does not stop Azure
billing and does not revoke a leaked key.

When finished, inspect the **specific resource group created by your environment**
and delete it from Azure Portal only after confirming its subscription and scope.
That removes the billable demo resources, including model deployments and tool
apps. Key Vault/Foundry soft-deleted objects can retain names; do not purge them
casually or delete another resource group to work around a name conflict. This
repository does not automatically delete, purge or change subscription resources.

The checked source tree can be staged in a new Git repository. Review the exact
files being added. `tools\release_check.py --archive .runtime\release\demo.zip`
creates a source-only ZIP after a clean scan; it never includes deployment state,
Python environments, databases, recordings, model assets or previous evidence.
Do not replace that allowlist with a broad ZIP/upload of your working directory.
