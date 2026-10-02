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
timestamp: "2026-10-02T20:00:48Z"
status: stable
sources:
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/tests/test_credentials.py"
  - "services/api/tests/test_run_groups_api.py"
  - "services/api/tests/test_run_groups_api_replay.py"
  - "services/api/tests/test_run_groups_api_intent.py"
verified:
  by: "store-nothing"
  at: "2026-10-02T20:00:48Z"
  method: "Store nothing, layer 4 (SN-U9, 2026-10-02): test_credentials.py stopped passing bundle_root to the enqueue helpers, which no longer take it; the retry scenarios, refusals and spend-limit test this ADR cites are unchanged. Attestation only."
  details: "Earlier: Attestation only (user_cli_models, 2026-10-02): replace_credential_secret and revoke_credential now also call drop_credential_listings, which deletes only that credential's stored CLI model lists; the retry selection and validation rules here do not read stored lists; read against the credentials.py diff, so no claim here moved. Earlier: Continue until budget (2026-10-02): read against run_groups._canonical_run_intent; retries copy the child job config, so a retry keeps its continuation record. AWS Batch retired (2026-10-02): the mapped run-group tests lost only their AWS cases (per-execution fan-out, slot ceiling, waves, one AWS replay) and gained a parallelism refusal; re-read the credential-binding and retry sections against run_group_retries.py (target_ordinal now always from the slot) and the remaining credential-retry tests, all green; nothing this ADR decides changed. Earlier: Continue until budget (2026-10-02): test_run_groups_api.py's two pre-change digest emulations also pop continue_until_budget, which the run intent drops when unset; retry authority and lineage unchanged. Earlier: Custom benchmarks, layer 1 API (2026-09-30): test_run_groups_api.py's two pre-change digest emulations also pop custom_benchmark_id; retry authority and lineage unchanged. Earlier: Restores the 'Platform-funded retries are the owner's' section, dropped when the PR 503 merge conflict took main's whole file."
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
or explicitly select a credential for a new run. In-place replacement now exists:
`PATCH /settings/credentials/{id}` with a `secret` keeps the id, so a retry bound
to that id runs on the replaced secret once its health is runnable. A user-funded
gateway route records the key it was admitted on, so a run queued before an edit
refuses to launch and a retry re-admits the new key. Approval receipts remain
deferred: no other job records which secret version funded it, so a past trial's
credential row shows the current key's hint. A generic retry does not
grant consent.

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
create blocked jobs. Each stack's sweep considers only its own deployment's rows
(`job_submissions.deployment`), so a localhost sharing the database never
schedules a hosted run's retry.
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

Since 2026-09-29 new runs keep no such copy: the launch refuses a revoked injected
credential under the same lock and sets `job_submissions.log_redaction_by_pattern`,
retries and automatic grader retries inherit nothing, and their logs are scrubbed on
read by vault material and token patterns. Copies made before then keep the rules
above until their runs are purged; the weekly `secret-gc` Schedule reclaims
unreferenced material.

## Platform-funded retries are the owner's (2026-09-25)

`retry_run_group_failures` takes `may_spend_platform` for the acting principal and raises `RunGroupRefused` after the group authorization check when the group spends the platform gateway. A clone keeps the original submitter, so the check cannot rely on the submitter.

## Custom benchmark source (2026-09-30)

`test_run_groups_api.py`'s two emulations of the pre-change request digest now pop
`custom_benchmark_id` too, because the request models gained that optional
source. Retry authority, lineage and credential recovery are unchanged, and
`test_run_groups_custom_source.py` pins the dataset request digest to its
pre-change value.

## Continue until budget (2026-10-02)

An unset `continue_until_budget` is dropped from the run intent digest like an
unset `max_concurrency`, so the pre-change digest emulations pop it too. Retries
copy the child job's config and keep its continuation record; credential identity
is unchanged.
