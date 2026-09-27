---
type: adr
title: "ADR-0009: Retries Preserve the Original Credential Identity"
description: "Remove implicit default or sole-credential substitution from run-group retries; record unusable bindings as terminal retry refusals."
resource: "services/api/src/ge_api/services/credentials.py"
tags:
  - adr
  - credentials
  - security
  - retry
timestamp: "2026-09-23T23:30:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/tests/test_credentials.py"
  - "services/api/tests/test_run_groups_api.py"
verified:
  by: "controller"
  at: "2026-09-25T20:00:00Z"
  details: "PR 473 review follow-up: a full agent retry is a new source execution and leaves source_agent_job_id unset; only grader-only replacements retain the original agent edge, including repeated grader retries. Credential selection and validation remain unchanged with no default or sole-credential substitution. Re-read against run_group_retries.py and verified by the 8,289-test Python gate."
  method: "Temporal job execution (2026-09-25): the automatic retry sweep became the `automatic-retry-sweep` Schedule and a job's own finish step, so 'Subsequent ticks' now reads 'Subsequent sweeps'; test_run_groups_api.py asserts the image-publish hold through wait_reason instead of the dropped pending_image_publish_* columns, and a frozen replacement copies its source's hold. Re-read against run_group_retries.py: reresolve_for_retry, the refusal prefix, the 409 and rollback are unchanged; API run-group suite green. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: ticket 442 (2026-09-23): test_credentials.py gained a read-model test for default_max_concurrency; like the 461 test it asserts nothing about retries -- unaffected. Earlier: ticket 460: test_credentials.py gained two new tests (credential-options lists deepseek; a deepseek registration attempt is xfail-documented as blocked on the credential_provider enum). Re-read against run_group_retries.py and the retry loop this ADR governs -- neither changed and DeepSeek cannot yet be retried since it cannot yet be registered. Earlier: ticket 458 (2026-09-21): the operator retry response now counts skipped slots by refusal code; a credential refusal is counted as `credential_unavailable` with no message text. Sentence added under Enforcement and recovery; the whole note re-read against run_group_retries.py (the operator retry loop and _refusal_code): the 409 on a fully credential-refused batch, the rollback and the retained diagnostic are unchanged. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 430: test_run_groups_api.py adds coverage for the projected credential_source/judge fields; merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groupsmerged main after ticket 427 landed; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 415: retries copy sandbox_disk_gib with the rest of the source job's execution identity; then as before; then as before: PR 387 r4: run-group digest test extended; retry rule unchanged; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r1: run-group alias replay test added; retry rule unchanged; then as before: launch-options layer 2: run-group tests pop empty agent_options from legacy digests; retry rule unchanged; then as before: PR 384 r1: run-group test adds an effort-cohort fingerprint case; explicit-credential retry behaviour unchanged; then as before: Combined PR347 refresh locking with PR348 CheaperInference BYOK cancellation. Recorded credential identity and job-before-credential lock order remain explicit; focused credential, API, and worker checks passed. No live migration or deployment claimed. Earlier (main): Ticket 461 (2026-09-22): `test_credentials.py` gained the spend-limit settings test; retry authority and the accepted scenarios this ADR records are unchanged. Earlier: ticket 458 (2026-09-21): the operator retry response now counts skipped slots by refusal code; a credential refusal is counted as `credential_unavailable` with no message text. Sentence added under Enforcement and recovery; the whole note re-read against run_group_retries.py (the operator retry loop and _refusal_code): the 409 on a fully credential-refused batch, the rollback and the retained diagnostic are unchanged. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 430: test_run_groups_api.py adds coverage for the projected credential_source/judge fields; merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groupsmerged main after ticket 427 landed; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 415: retries copy sandbox_disk_gib with the rest of the source job's execution identity; then as before; then as before: PR 387 r4: run-group digest test extended; retry rule unchanged; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r1: run-group alias replay test added; retry rule unchanged; then as before: launch-options layer 2: run-group tests pop empty agent_options from legacy digests; retry rule unchanged; then as before: PR 384 r1: run-group test adds an effort-cohort fingerprint case; explicit-credential retry behaviour unchanged; then as before: Combined PR347 refresh locking with PR348 CheaperInference BYOK cancellation. Recorded credential identity and job-before-credential lock order remain explicit; focused credential, API, and worker checks passed. No live migration or deployment claimed. Earlier (main): ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's REWARDKIT_MODEL registry check in test_credentials.py now exercises shape validation instead of a frozen list); the operator retry loop and credential-refusal accounting are unchanged. ticket 458 (2026-09-21): the operator retry response now counts skipped slots by refusal code; a credential refusal is counted as `credential_unavailable` with no message text. Sentence added under Enforcement and recovery; the whole note re-read against run_group_retries.py (the operator retry loop and _refusal_code): the 409 on a fully credential-refused batch, the rollback and the retained diagnostic are unchanged. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 430: test_run_groups_api.py adds coverage for the projected credential_source/judge fields; merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groupsmerged main after ticket 427 landed; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 415: retries copy sandbox_disk_gib with the rest of the source job's execution identity; then as before; then as before: PR 387 r4: run-group digest test extended; retry rule unchanged; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r1: run-group alias replay test added; retry rule unchanged; then as before: launch-options layer 2: run-group tests pop empty agent_options from legacy digests; retry rule unchanged; then as before: PR 384 r1: run-group test adds an effort-cohort fingerprint case; explicit-credential retry behaviour unchanged; then as before: Combined PR347 refresh locking with PR348 CheaperInference BYOK cancellation. Recorded credential identity and job-before-credential lock order remain explicit; focused credential, API, and worker checks passed. No live migration or deployment claimed. Earlier (main): Ticket 461 (2026-09-22): `test_credentials.py` gained the spend-limit settings test; retry authority and the accepted scenarios this ADR records are unchanged. Earlier: ticket 458 (2026-09-21): the operator retry response now counts skipped slots by refusal code; a credential refusal is counted as `credential_unavailable` with no message text. Sentence added under Enforcement and recovery; the whole note re-read against run_group_retries.py (the operator retry loop and _refusal_code): the 409 on a fully credential-refused batch, the rollback and the retained diagnostic are unchanged. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 430: test_run_groups_api.py adds coverage for the projected credential_source/judge fields; merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: reviewed against this note after a change to a file this concept is also mapped to (user-set max concurrency for subscription-routed run groupsmerged main after ticket 427 landed; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: ticket 415: retries copy sandbox_disk_gib with the rest of the source job's execution identity; then as before; then as before: PR 387 r4: run-group digest test extended; retry rule unchanged; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r1: run-group alias replay test added; retry rule unchanged; then as before: launch-options layer 2: run-group tests pop empty agent_options from legacy digests; retry rule unchanged; then as before: PR 384 r1: run-group test adds an effort-cohort fingerprint case; explicit-credential retry behaviour unchanged; then as before: Combined PR347 refresh locking with PR348 CheaperInference BYOK cancellation. Recorded credential identity and job-before-credential lock order remain explicit; focused credential, API, and worker checks passed. No live migration or deployment claimed."
  status: pass
related:
  - "okf/adrs/adr-0008-platform-owned-subscription-refresh.md"
  - "okf/architectures/auth-byok-run-security-spec.md"
depends_on:
  - "okf/architectures/auth-byok-run-security-spec.md"
---

# ADR-0009: Retries Preserve the Original Credential Identity

## Decision

Accepted for the bounded PR06 compatibility change in the auth/BYOK rollout.
This supersedes **only decision 4, Retries re-resolve**, in ADR-0008. Its historical
text and the separate platform-owned refresh decision remain preserved.

Each retry retains the original credential ID for every role it executes while
that credential belongs to the run owner and its metadata health remains runnable. A revoked,
expired, unsupported, missing or foreign-owner credential refuses admission.
A newly saved key, a sole compatible candidate, a changed default and an admin
retry action confer no authority to substitute another credential. OAuth cannot
fall through to API-key funding.

The response tells the owner to reconnect the original credential where supported,
or explicitly select a credential for a new run. In-place credential replacement
and its approval receipts remain deferred. A generic retry does not grant consent.

Ticket 182 adds single-slot grader-only regrades of retained output. Those retain
and validate the original judge credential; a revoked agent credential is irrelevant
because the agent never runs. Multi-slot full reruns continue to validate both
roles. Inferred retry reason codes change failure selection, not credential identity.

## Enforcement and recovery

`reresolve_for_retry` validates the original bindings without querying candidate
credentials. Run-group retry admission runs this check before constructing a
replacement job, cloning gateway intent or reserving retry lineage. Existing
budget limits, idempotency and attempt lineage continue to apply.

The automatic scheduler persists `replacement_refused` and its actionable error
against the source execution. Credential failures use the stable machine prefix
`credential_unavailable:` followed by a single space in the existing error column,
independent of the human message. Retry diagnostics include the role, health and recovery guidance but omit
credential labels, because administrators can retry another owner's group and
read persisted refusal details. Subsequent sweeps do not rescan that execution or
create blocked jobs.
Until ticket 445 the manual retry endpoint and eligibility reads recognized only
this credential subtype in addition to ordinary budget/count exhaustion. Ticket 445
(principal: "everything should be retryable") opens manual retry to any failed,
uncancelled run: a registry-retryable one once the automatic scheduler has recorded
any decision, and any other, a model's own failure included, as a
`platform_failure` at once. This decision still guards every one of those doors, because each
replacement goes through the same `reresolve_for_retry` and so still requires the
original credential identity.
Every manual attempt revalidates the original binding.

When no operator replacement can be created because of a credential, the endpoint
returns HTTP 409 with its actionable detail, and rolls back the request so the
same idempotency key can succeed after recovery. For a partially successful batch,
the refused source retains the credential diagnostic and manual eligibility.
Since ticket 458 the response also counts those slots in `skipped_reasons` under the
machine code `credential_unavailable`, never under the message, so the count carries
no role, health or label text.
Restoring the same credential permits an explicit manual retry under the existing
budget policy; automatic scheduling is not silently rearmed by a Settings change.

Rollback must retain this refusal boundary. Restoring automatic substitution would
reintroduce unauthorized credential/account selection and requires a new decision.

## Scope and validation

The source-build review follow-up adds `task_image_build_setup_failed` to the
existing bounded group retry vocabulary for both execution phases. The original
credential identity and revalidation requirements above still apply.
`test_source_builder_setup_failure_enters_bounded_group_retry` checks the retained
failure classifier for agent and grader jobs. The complete run-group API suite
passed within the 355-test focused validation of commit `89adadfb`.

This is metadata-based admission, not a complete credential lifecycle or dispatch
authority implementation. It does not prove that stored material can be fetched,
that a provider accepts a token, or that a token cannot be revoked after admission.
PR04, durable versions, dispatch-time authority, vault migration and replacement
consent are separate work. Existing same-identity OAuth refresh is unchanged.

Focused tests cover sole/default candidates, both credential roles, owner and admin
manual retries, OAuth/API funding isolation, invalid bindings, allocation refusal,
and automatic scheduling without repeated attempts. Verification on the isolated
`ge_test_auth_explicit_retry` database: the credential and run-group API suites
passed **194 tests**; the final targeted retry subset passed **12 tests** after the
foreign-owner scheduler case was added. The two modified service modules passed
mypy and Ruff, and repository formatting required no further changes. These suites
retain budget and lineage regression coverage; the controller owns the push gate.

## Review

The old default-selection tests intentionally change from successful substitution
to refusal; the new requirement changes their expected behavior. Valid original
bindings have separate successful manual and automatic cases. PR242 review
identified missing HTTP recovery and swallowed refusal details.
The follow-up run-group suite passed 106 tests, including same-key recovery after
HTTP 409, idempotency rollback/replay and partial-batch diagnostic retention.
After integrating ticket 182, the combined run-group suite passed 120 tests. Its
cross-path matrix covers agent reruns and judge-only regrades, explicit and inferred
reason codes, expired original judges with a different default, unused revoked
agent credentials, and same-credential recovery/idempotent replay.
No claim is made that the full auth/BYOK rollout or its lifecycle review gates are
complete.

## Test consolidation (2026-09-10)

The HTTP recovery matrix still exercises all sixteen budget, execution-stage,
principal, and reason-selection combinations. Four collected budget/stage cases
share their expensive benchmark setup, then isolate each principal/reason scenario
in a rollback savepoint and verify the original database state is restored.
Credential refusal, redaction, same-binding recovery, and idempotent replay
assertions remain. This changes test setup cost and reporting count, not retry
authority or the accepted scenarios; detailed evidence is in
`docs/testing/python-audit.md` (PY-R8). `test_credentials.py` also hosts the 461
spend-limit settings test, which asserts nothing about retries.


## Diagnostic masking retention (2026-09-11)

PR347 copies injected masking inputs into SecretStore before job launch and adds
only opaque job-log references to the existing GC registry. These copies survive
normal rotation, but explicit credential revocation immediately invalidates
associated contexts, including inherited regrade copies. User erasure nulls the
credential association and also invalidates reads. Worker cleanup physically
deletes at most 32 invalidated copies per pass, retaining retry/completion state.
Durable invalidation prevents partial masking or legacy fallback during cleanup. The copies never supply execution or retry
credentials; the original binding and retry authorization rules still apply.
Job deletion releases the references for serialized garbage collection. Missing
or corrupt copies refuse the diagnostic read. This is read-time masking, not
capture-time sanitization of raw artifacts. See the retained-job-log section in
[run submission](../architectures/run-submission.md).
