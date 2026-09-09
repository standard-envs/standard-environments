# Native launch contracts implementation plan

> **For agentic workers:** Use `superpowers:executing-plans` inline in the existing isolated worktree. The repository requires Sonnet delegation, which is unavailable in this session. Follow test-first steps below; later integration milestones remain part of the active goal.

**Goal:** Implement the trusted, task/model/runtime-specific launch-profile resolver used by the subsequent API, worker and GUI onboarding work.

**Architecture:** Keep discovery separate from launch authority. Approved custom bindings declare their model API operation; immutable profiles describe a specific task/runtime/model pairing, and separately retained evidence binds to that profile's content identity. A pure resolver produces approved Harbor agent configuration or an actionable refusal without allocating credentials, jobs or spend.

**Tech stack:** Existing Python 3.13 environment, Pydantic, pytest, Harbor configuration dictionaries. No dependencies or database migrations.

**Spec:** `docs/superpowers/specs/2026-09-09-benchmark-native-gui-onboarding-design.md`

## Global constraints

- Harbor owns lifecycle, cancellation, artifacts and grading.
- No source dataset or historical trial edits; prepared tasks have new identities.
- Profile data is server-owned, never accepted from a browser as authorization.
- Reuse existing credential, gateway and spend mechanisms in later consumers.
- No public admission change until actual retained pairing evidence and launch integration pass.
- Local Docker first; GCP requires remotely usable image identities and its own proof.
- First ten variants and subsequent candidates remain required follow-on milestones, not replaced by this library deliverable.
- Run focused tests, with `-c pyproject.toml` and `set -o pipefail`; use an isolated database for later database-bearing tests.
- Pin dependencies exactly and retain the 14-day quarantine. No new dependency is needed here.

## File responsibilities

- `packages/ge-core/src/ge_core/harbor/custom_agents.py`: existing approved import/revision authority plus model API operation.
- `packages/ge-core/src/ge_core/harbor/native_launch.py`: immutable profile/evidence/registry contracts, canonical identity and pure exact-pairing resolver.
- `packages/ge-core/tests/test_native_launch.py`: behavioral fixtures covering selected configuration, drift, invalid records, ambiguity and retention.
- `okf/agents/integration.md`: public maintainer contract for server-owned profiles and distinction from launch enablement.
- `okf/agents/implementation-status.md`: observed verification and remaining integration work.

## Task 1: Exact profile resolution and immutable configuration

**Interfaces produced:** `NativeLaunchProfile`, `NativeLaunchEvidence`, `NativeLaunchRecord`, `NativeLaunchRegistry`, `NativeLaunchRequest`, `NativeLaunchRefused`, and `resolve_native_launch(registry, request, *, now) -> NativeLaunchProfile` in `ge_core.harbor.native_launch`.

Profiles carry harness, upstream revision, adapter SHA-256, task digest, named image digests, model ID, model API operation, lane, and canonical non-secret `agent_kwargs_json`. Named images use immutable `(service, image)` records. Keep kwargs encoded internally to prevent mutation of nested dicts after identity/evidence verification; `agent_entry()` decodes a fresh dictionary each call.

Evidence carries profile ID, retained trial ID/result digest, recorded timestamp and expiry. Registry loading is an operator boundary: structural validation does not manufacture proof from a boolean or qualify caller-provided records.

- [x] Write a successful exact-match test using a fixture registry, then assert the returned Harbor entry contains the approved import and the original model/kwargs:

```python
profile = resolve_native_launch(registry, request, now=NOW)
assert profile.agent_entry()["kwargs"] == {"timeout_sec": 900}
assert (
    profile.agent_entry()["import_path"]
    == "ge_core.benchmark_agents.archipelago:ArchipelagoLoopAgent"
)
```

- [x] Run `python -m pytest -c pyproject.toml packages/ge-core/tests/test_native_launch.py -q`; observe missing-contract failure before production code.
- [x] Implement canonical serialization using `json.dumps(..., sort_keys=True, separators=(",", ":"), allow_nan=False)` and SHA-256. Profile identity excludes external evidence, so evidence can bind to it without a circular hash.
- [x] Implement exact selection, evidence identity, current adapter/revision, task/image/model/operation/lane and timestamp checks. Never choose the first of two matching profiles silently.
- [x] Run the new suite plus `packages/ge-core/tests/test_agent_catalog.py` and `services/api/tests/test_agent_catalog_api.py`; retained public admission tests must still pass.

## Task 2: Fail-closed boundary and retry identity

**Consumes:** Task 1 public types and resolver.
**Produces:** Rejection behavior for invalid/mutable inputs and optional `profile_id` on `NativeLaunchRequest` for frozen retries.

- [x] Add table-driven negative tests for changed task/model/image/adapter/lane, unknown harness, upstream drift, mismatched API operation, future/expired evidence, missing evidence, duplicate/ambiguous records and wrong frozen profile ID.

```python
with pytest.raises(NativeLaunchRefused):
    resolve_native_launch(
        registry, request.model_copy(update={"model": "openrouter/other"}), now=NOW
    )
```

- [x] Add validation tests for malformed digests, mutable image tags, duplicate service names, non-object/nonfinite kwargs and attempts to override import, model or credential channels through kwargs. Add nested-output-mutation tests: mutating a returned agent dictionary cannot change the profile identity or the next execution dictionary.
- [x] Observe the uncovered behaviors failing before extending production validation.
- [x] Implement the exact refusals, preserving structural errors as explicit validation errors and compatibility failures as `NativeLaunchRefused`.
- [x] Run all three focused suites, ruff formatting/lint and mypy for both changed core files. Review each rejection against one realistic unsafe launch mutation.

## Task 3: Document and checkpoint the foundation

**Consumes:** Actual test output and Task 1/2 contracts.
**Produces:** A local committed foundation with linked OKF documentation; no false GUI-completion claim.

- [x] Update the integration runbook and implementation checkpoint with the observed counts, typed interface and trust boundary. Record that the API still refuses all ten until it consumes qualifying profiles.
- [x] Update the OKF index to show the design is approved and link this plan. Regenerate the four graph artifacts.
- [x] Run strict OKF validation with `--external-root .notes`, impact, freshness and `git diff --check`.
- [x] Commit only owned files and record red/green evidence. No push or deployment.

Local checkpoint: `7fc39ca3`. Continue with
[native gateway integration](2026-09-09-native-gateway-integration.md).

## Verification and review

Observed red/green: absent module first; then 18 rejected-input cases failed against
the minimal implementation; all 60 launch-contract tests plus 10 existing catalog
tests passed after implementation. Positive controls cover all ten binding names
and all four native families' service/generation options. Full repository Ruff
lint passed; mypy passed for both changed source files. Strict OKF checked 68 files
with zero errors/warnings; impact has no missing updates or required unmapped
paths, and freshness introduces no findings. The existing Starlette/httpx warning
remains unrelated. No live trial or GUI verification occurred in this subproject.

## Review

Inline only under the repository's no-unsolicited-independent-review ruling.
The cleanup pass applied no behavior changes. Reuse/quality/efficiency applied
counts: 0/0/0. Two proposed cleanups were skipped: importing private JSON helpers
from gateway/evidence modules couples independent boundaries and changes errors;
caching computed profile hashes adds state with no measured hot-path need.
Preserved the resolver's defensive evidence-identity check despite validation at
registry load. Operator audit, actual source/task/image derivation and downstream
route validation remain required; these fixture contracts are not live proof.

## Required follow-on plans; active goal remains open

These depend on the foundation and need their own concrete file-level steps once its interfaces are tested:

1. **Gateway/credential integration:** project custom routing declarations through `harness_registry.py` and `harbor_roster.py`; retain real protocol-specific proof. No credentialless fallback.
2. **API/worker enforcement:** consume profiles in task submission, draft runs, retries and group-wide preflight; freeze identity in existing execution storage and revalidate it at the worker boundary. Reuse `run_groups.select_tasks` visibility and canonical publication selection.
3. **GUI:** expose read-only selection compatibility; consume it in the workbench and benchmark launcher via the shared selector. Test late responses, selection/lane/model changes, pagination, refusal reasons and real browser launch/results.
4. **Native pairing validation:** bounded real task trials for all five Archipelago variants, native Handbook OpenHands, Atlas and all three EnterpriseOps strategies. Package required task services and original prompt boundaries, remediate Atlas findings, retain usage/artifact/grader/cancellation evidence, and enable each qualifying profile.
5. **Additional acquisitions:** onboard the approved design's further candidates when provenance, license and task lifecycle prerequisites allow. Keep genuine blockers explicit; do not declare the broader goal achieved after the first ten or this foundation.

Acceptance for these follow-ons remains exactly the approved design's criteria. This plan neither enables adapters nor substitutes fixture proof for live trials.
