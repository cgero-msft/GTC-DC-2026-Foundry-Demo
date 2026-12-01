# Diagnosis persistence service — implementation only

This separate REST service performs no inference, action, MCP, order, scheduling,
or sync operation. Its only storage calls are primary exact-key reads and
`create_entity` in `idempotency/deep_diagnosis`. It never creates a table, updates,
deletes, lists, repairs a row, or substitutes another key.

## Configuration and authentication

All seven identifiers/settings below are required and nonsecret:

| Setting | Contract |
|---|---|
| `DIAGNOSIS_CACHE_TENANT_ID` | Confirmed single-tenant GUID |
| `DIAGNOSIS_CACHE_API_CLIENT_ID` | Registered API client GUID, v2 token audience |
| `DIAGNOSIS_CACHE_ALLOWED_PRINCIPAL_ID` | Actual hosted agent principal GUID |
| `DIAGNOSIS_CACHE_ALLOWED_CALLER_CLIENT_ID` | Actual hosted caller client GUID, exact `azp` |
| `SERVICEUAMI_CLIENT_ID` | Different service UAMI client GUID, outbound Table only |
| `STORAGE_TABLE_ENDPOINT` | Keyless primary Azure Table HTTPS endpoint |
| `STORAGE_TABLE_NAME` | Exactly `idempotency` |

`ROUTER_DEPLOYMENT` optionally supplies one additional forbidden model alias.
Unknown service settings and unresolved IDs block startup. There is no anonymous
health route; future ACA probes must be TCP.

Retain ACA EasyAuth `Return401` and its exact principal/client allowlists. The
application independently validates bearer signatures with PyJWT/cryptography:
RS256 only, bounded safe `kid`, exact issuer/tenant/API audience, integer
expiry/not-before/issued-at, exact hosted `oid`/`azp`, and the route's application
role. It rejects `scp` and user `idtyp`; optional `idtyp` absence does not bypass
the signed exact application-principal allowlist. Identity headers never
authorize requests. App-role assignments are not Azure RBAC.

The only online authentication URL is the configured tenant's fixed
`https://login.microsoftonline.com/<tenant>/discovery/v2.0/keys`. No discovery
from a token issuer, proxy-environment trust, redirect, or automatic HTTP retry
is permitted. Responses are bounded to 128 KiB and three seconds; refresh is
serialized, cached for one hour, and limited to one attempt per 30 seconds.
Expired/unavailable keys return explicit 503, never anonymous allowance.
Custom claims-mapping keys, sovereign endpoints, and v1 tokens are unsupported.

Official contracts:
[v2 audience and caller claims](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference),
[issuer and JWKS validation](https://learn.microsoft.com/en-us/entra/identity-platform/access-tokens),
[ACA application-role authorization](https://learn.microsoft.com/en-us/azure/container-apps/authentication-entra).

## API and durability

All three routes are POST under `/v1/deep-diagnosis/cache/`:

* `lookup`: `{idempotency_key,request:{asset_id,question,evidence}}`, Read role.
* `commit`: same plus `result:{answer,model}`, Commit role.
* `read`: `{idempotency_key}`, Read role; no Phase9 integration or grant.

Success is `{outcome,entity:{PartitionKey,RowKey,request,result,created_at}}`,
with decoded request/result objects. Lookup/read return 200 `cached`; verified
new inserts return 201 `created`; existing/race winners return 200 `replayed`.
Same request plus a different candidate result preserves the stored winner.
Different requests at one key return 409 `idempotency_conflict`.

Errors are `{error:{code,message,retryable}}`. An authoritative missing entity
alone yields 404 `cache_miss`. Missing tables, authorization/transport failures
and invalid rows yield 503, never a miss. Unreconciled writes return 503
`commit_unconfirmed` with additional top-level `outcome:"unknown"`; retry the
same key/request/candidate only. Error messages contain no provider body,
evidence, token, claims, or key. Access logging is disabled.

The operation deadline is 15 seconds, with per-call timeouts and a reconciliation
read after every insert reply. A reported insertion alone is not success.
Admission is capped at 16 local operations; overload returns 429. This is not
a distributed inference lock or a spending cap. Racing callers can pay for
two diagnoses while storing one immutable winner.

## Shared contract and independent packaging

Only `__init__.py` and `contract.py` need staging with the hosted caller.
Helpers are `validate_key`, `decode_json`, `canonical_json`, `validate_request`,
`validate_result`, `validate_entity` (Table strings), `validate_api_entity`
(REST objects), and `build_entity`. `ContractError` has `code` and `status`.
Use `router_deployment=` when validating results/entities. Property-order
normalization does not trim or case-fold request strings; the served model is
trimmed as in the prior result validator.

The approved plan's UTF-16 byte bounds and empty-evidence allowance intentionally
replace the old smaller character-count bounds. Keys remain unchanged. Complete
serialized properties, not just individual fields, must fit 64 KiB.

The standalone requirements pin all direct/transitive runtime dependencies;
no Agent Framework, Foundry, MCP, model, or root-project extras are included.
The Dockerfile uses a verified public Python 3.13 linux/amd64 manifest and runs
as UID/GID 10001. A future approved build must use the project-root context and
`src/diagnosis_cache/Dockerfile`; `Dockerfile.dockerignore` permits only six
source/manifest files and excludes environments, keys, data, logs and caches.

No image build, upload, cloud deployment, consent, role assignment, Table write,
or live acceptance was performed. Offline fake-transport tests establish code
behavior only. Actual Entra/hosted token shape, tenant entitlement, deployed
EasyAuth, service network/RBAC and image installation remain separate live gates.

## Verified offline

The 98 focused tests pass without warnings in both unchanged project environments:
`.venv-local` uses cryptography 46.0.3/PyJWT 2.15.1/Starlette 1.10.0;
`.venv-agent` uses cryptography 50.0.2/PyJWT 2.15.1/Starlette 1.9.0.
No environment was modified or package installed. This cross-version validation
does not claim an executed image build with the complete standalone lock.

Focused Ruff check and format check pass. Actual production factory construction
and async resource shutdown also passed with the installed Azure Identity 1.26.0,
Azure Tables 12.7.0 and Azure Core 1.41.0, without requesting a token or contacting
Storage. Public PyPI metadata verified all 31 pinned packages, complete dependency
closure, constraint compatibility and available Linux/amd64 Python 3.13 wheels.

Run the focused suite with `python -B -m pytest -q tests\diagnosis_cache`;
direct pytest caches and any fixtures under the project's `.pytest_cache`.
The coordinator owns aggregate project acceptance and BUILD_LOG/DECISIONS updates.
