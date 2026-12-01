# Validation

This report distinguishes a verified, redistributable source package from a
fresh Azure deployment or a new machine's offline/microphone qualification.
The latter require the attendee's own account, entitlements and hardware.

## Completed checks

| Check | Result |
| --- | --- |
| Never-interrupted isolated CPython 3.13 application/client install with the supplied constraints | Passed; `pip check` reports no broken requirements |
| Effective dependency versions | Constraints use unique effective distributions, with no editable/local paths or credential-bearing URLs; the clean install's wrapt code and metadata both report 1.17.3 |
| Complete staged Python suite | **714 passed, 4 skipped** in the native Windows environment |
| CPU scheduling and MCP transport in a compatible OR-Tools environment | **37 passed**, including the four cases unavailable in the native ARM64 environment; three upstream SWIG deprecation warnings |
| JavaScript UI behavior | **13 passed**: PTT races, raw review/Ask, typed edits, safe text rendering, truthful route/model/counters and error states |
| Whole-tree Ruff | Passed |
| Main and optional diagnosis Bicep compilation | Both passed with local Bicep 0.48.1; no Azure sign-in or deployment |
| Actual SDK 2.5 configuration contract | Configuration constructed/validated successfully; no manager, model download, model load or microphone started |
| Packaged internal import closure | No unresolved internal module dependencies |
| Local fixture preparation | 80 validated rows across eight seed tables, three manuals and FTS snapshot; labelled fixtures, not a live cloud read |
| Repeat preparation | Preserved the identical immutable snapshot rather than overwriting it |
| Source-only ZIP/extracted clone | Seven supported commands passed with inherited Azure/Foundry/local configuration removed, including preparation, repeat preparation and source verification |
| Private-file/binding scan | No findings in the publishable source; generated/private state excluded by the source allowlist and Git rules |
| Publication | Local Git staging repository only; no remote, commit, push or GitHub publication performed |

The four native-environment skips are OR-Tools compatibility cases, not hidden
failures or passed tests. They were separately exercised in the compatible CPU
interpreter against this staging source. No private historical evidence is needed
by the public tests: the former saved-evidence relevance regressions now use
portable synthetic fixtures with the same grounding/completeness distinction.

The cloud setup/secret-storage tests are injected, not live Azure tests. They
cover explicit plan/apply and subscription scoping, memory-only secret transport,
source staging and restricted templates; they do not prove an Azure deployment
or Marketplace entitlement exists.

## Changes made after these checks

On 30 November 2026, after the checks above, the source was cleaned up for
publication. The results in the table describe the tree **before** these
changes.

- Removed files that no supported command, test or document used: an internal
  build log, four unused runtime modules, three unused scripts, an unused
  requirements file, a source-hash listing, and the earlier console page with
  its script and stylesheet.
- The address `/` now redirects to `/floor`. The test for that page was updated
  to match.
- Package installation now retries on a slow network (`setup --install` and the
  GitHub workflow).
- The architecture slide was added as `docs/images/architecture.png`, and the
  source check now accepts PNG images in that one folder, with a test.
- The documents were renamed and rewritten, and two test skip messages and one
  printed hint were reworded. No agent, tool, prompt, evaluation or
  infrastructure code was changed.

Re-checked after the changes, on macOS with CPython 3.13 and the pinned
dependencies: the Python suite gives the same result as the untouched tree on
that machine (712 passed, 4 skipped, and the same 2 Windows-only memory tests
failing), whole-tree Ruff passes, the source check reports no findings across
195 files, and no module imports a removed file.

The repository's GitHub workflow then ran on a hosted Windows x64 runner with
CPython 3.13 (1 December 2026 UTC), and every step passed: 714 passed and 4
skipped in the Python suite, 13 of 13 JavaScript UI tests, Ruff, the source
check, fixture preparation and the main Bicep compilation.

**Still not done after the changes:** a run on the original Windows on Arm
machine, the optional diagnosis Bicep compilation, and anything that needs a
real model, a microphone or Azure. Those remain as listed under "Intentionally
not claimed".

## Reproduce the local checks

After README setup, from this clone:

```powershell
$py = Join-Path $PWD '.runtime\venv\Scripts\python.exe'
& $py -m pip check
& $py -m pytest -q -rs --basetemp .runtime\test-run
& $py -m ruff check .
node --test tests\local_runtime\test_console_floor_ui.cjs
az bicep build --file infra\main.bicep --outfile .runtime\main-check.json
az bicep build --file infra\diagnosis-service.bicep --outfile .runtime\diagnosis-check.json
& $py scripts\demo.py verify
```

Use a new pytest `--basetemp` directory for a separate retained run. Long Windows
paths can cause misleading fixture/cache failures, so use a short writable clone
location. Install `.[scheduler]` only in a compatible CPU solver environment,
not the native ARM64 model SDK environment. The cloud MCP image targets
Linux/amd64 and includes the pinned CPU solver dependencies.

An initial broad/quiet dependency attempt was stopped during slow feed resolution.
A first constraint export exposed duplicate distribution metadata; generation
was corrected to unique effective versions and guarded by a focused test. The
final locked installation was created in a new, never-interrupted environment
and the complete suite rerun there. No SDK code or installed package files were
patched to force a pass.

## Intentionally not claimed

- No fresh attendee subscription was selected, authenticated, provisioned,
  policy-checked or billed during this packaging task.
- The official Azure validation workflow was started, but is **not** marked
  Validated for deployment: environment/auth/subscription/policy/ARM preview
  steps belong to the attendee's own environment. The Azure MCP schema service
  was unavailable; local template compilation and package checks are separate.
- No ACR build, hosted-agent deployment, real cloud inference, new portal trace
  visibility, real physical disconnect cycle or live microphone run occurred
  in this staging folder. No old credentials, model assets, run outputs or
  qualification receipts were substituted for those proofs.
- Hosted-instance/Toolbox grants, Fireworks onboarding, current model quota and
  regional/preview availability must be verified in the attendee's subscription.
  Missing access is not fixed by changing identity or weakening authentication.
- No cross-platform or different-model qualification is inferred from this
  Windows demo. Follow the walkthrough on the actual stage hardware.

Private build/test artifacts are not part of the repository's publishable tree.
Use the source-only release builder, review staged files, and enable GitHub secret
scanning before sharing. Pattern checks supplement the no-private-input export
process; they are not a guarantee against every possible secret format.
