# Native gateway integration implementation plan

> Execute inline with `superpowers:executing-plans`; repository-required Sonnet
> delegation is unavailable. This continues the approved GUI onboarding design.

**Goal:** Bring custom harness routing into the existing retained gateway registry
without inventing a credential lifecycle or making unqualified API launches possible.

**Architecture:** Approved bindings declare `GatewayChannel` delivery and their
package-owned source inputs. A content fingerprint includes those inputs and the
binding declaration. The existing registry projects these facts beside Harbor's
unchanged factory inventory. Custom gateway evidence must bind the exact native
operation, model and source. Task-specific profiles remain an additional gate.

**Constraints:** No dependency changes, model calls or public admission in the
declaration stage. Never use source HDD paths at runtime. Snapshot refresh must
notice changed custom source; retained Harbor proofs must not be silently lost.
Operation-specific proof is mandatory for Responses. Preserve existing scoped
credentials and gateway budget/cleanup behavior. Do not run full suites concurrently.

## Task 1: Source-bound delivery declarations

- Extend `packages/ge-core/src/ge_core/harbor/custom_agents.py` with delivery
  channels and explicit package-relative runtime/source inputs for four families.
  Keep one declaration per family reused across variants.
- Add `packages/ge-core/tests/test_native_gateway.py` first. Test all ten names,
  exact model/base/key mappings, actual adapter credential forwarding, stable
  source identity, identity changes after one source byte changes, missing input
  refusal and source independence from ambient working directory.
- Use existing `GatewayChannel`, not new credential or provider types. Archipelago
  uses explicit proxy env and an unchanged model name; Handbook's LiteLLM SDK needs
  its OpenAI-prefixed model; Atlas and EnterpriseOps hand the original model to an
  explicit OpenAI-compatible endpoint. Verify these against source and adapters.
- Fingerprints cover adapter, subprocess runner/shared helpers, installer and
  frozen dependency inputs plus the binding's revision/channel/operation metadata.
  They are content hashes, not proof that a live trial worked.
- Run the new tests and native launch/catalog tests; typecheck and lint changes.

## Task 2: Registry and retained proof integration

- Update `packages/ge-core/src/ge_core/harbor/harness_registry.py` to project
  custom rows after factory discovery. Keep `PINNED_HARNESS_PROVIDER_SUPPORT` and
  Harbor factory discovery unchanged. Extend the shared source/channel lookup
  seam rather than adding per-family branches to registry consumers.
- Extend retained proof serialization with native operation identity, maintaining
  old Harbor-only proof compatibility. Reject custom records without explicit
  operation and exact source/model evidence. Custom trial-result validation also
  checks the approved import and adapter runtime metadata; generic result presence
  alone is insufficient for custom task qualification.
- Require retained custom snapshot rows to match current declarations and source
  before cache reuse and execution planning. Project source errors as unavailable;
  no missing custom source may invalidate working Harbor-native rows.
- Add tests in `test_native_gateway.py` and the existing registry integrity suite
  for projection, bootstrap-only routes, proof round-trip, model/operation drift,
  unknown harnesses, stale source/snapshot refusal and unchanged native behavior.
- Do not remove `assert_api_agents_admitted` or the custom credential blocker in
  this task. API availability waits for a task-aware consumer and real profiles.

## Task 3: Documentation and checkpoint

- Update `okf/agents/integration.md` and implementation status with observed
  outcomes, source/operation checks and remaining API/worker/GUI gates.
- Regenerate OKF graphs; run strict validation, impact, freshness, focused tests,
  repository Ruff and relevant mypy; save owned files locally only.
- Record an honest inline `## Review` and exact commands/results. Do not count
  fixture routes as live gateway or benchmark evidence.

## Following work

Task-aware API/worker enforcement and GUI compatibility remain the next integration
subproject. All ten variants still need real qualifying runtime/task/model trials,
and eligible additional dataset-native candidates remain in the active goal.

## Execution checkpoint

Tasks 1 and 2 are implemented locally. Task 3 checks passed; local commit pending.
The three wrapper entrypoints now capture the shared runtime identity before
execution; the proof builder consumes that same declaration. This additional
producer seam was necessary so real future trials can provide the required facts.
No historical trial was edited to add them.

Observed red/green sequence: missing source-contract import; four absent projection
checks; four operation/model proof checks; six native trial identity checks; three
pre-execution identity checks; three malformed-snapshot checks. Each failed before
its implementation. Final focused run: 174 tests passed, one existing Starlette/
httpx warning. Repository Ruff passed, and mypy passed for six changed source files.
OKF strict checked 68 files without errors or warnings, impact has no missing
updates or required unmapped paths, and freshness introduces no findings.

Commands (all with `set -o pipefail`, multi-command gates also `set -e`):

```bash
PYTHONPATH=packages/ge-core/src:services/api/src /home/dave/Projects/general-environments/.venv/bin/python -m pytest -c pyproject.toml packages/ge-core/tests/test_native_gateway.py packages/ge-core/tests/test_harness_registry_integrity.py packages/ge-core/tests/test_native_launch.py packages/ge-core/tests/test_agent_catalog.py services/api/tests/test_agent_catalog_api.py packages/ge-core/tests/test_benchmark_agents_archipelago.py packages/ge-core/tests/test_benchmark_agents_process.py packages/ge-core/tests/test_benchmark_agents_handbook.py -q --tb=short
/home/dave/Projects/general-environments/.venv/bin/ruff check .
PYTHONPATH=packages/ge-core/src:services/api/src /home/dave/Projects/general-environments/.venv/bin/mypy packages/ge-core/src/ge_core/harbor/custom_agents.py packages/ge-core/src/ge_core/harbor/harness_registry.py packages/ge-core/src/ge_core/harbor/provider_support.py packages/ge-core/src/ge_core/benchmark_agents/archipelago.py packages/ge-core/src/ge_core/benchmark_agents/process.py packages/ge-core/src/ge_core/benchmark_agents/handbook.py
```

## Review

Inline only under the repository ruling. The existing external-CLI test failed
because its non-CLI inventory was closed over the previous 41-row registry; the
failure was reproduced alone, then the assertion was extended to the declared ten
custom rows. Its exact 36-CLI count and every existing gateway verdict remain.

Cleanup applied: reuse 1, quality 0, efficiency 0. The trial proof builder and
runtime wrappers now use one runtime-identity declaration. Deferred hash caching:
fresh source reads enforce drift checks and caching without invalidation weakens
that guarantee; no measured performance issue justifies it. No trust checks removed.

Remaining boundaries: these are trusted operator records, not caller authorization.
Declared operation metadata still needs actual wire/gateway evidence. Runtime
image/task/service qualification and public API/worker/GUI consumption remain open.
No model requests, image builds, GUI trials, publishing or deployment in this unit.
