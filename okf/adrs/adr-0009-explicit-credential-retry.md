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
timestamp: "2026-09-10T15:59:52Z"
status: stable
sources:
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/tests/test_credentials.py"
  - "services/api/tests/test_run_groups_api.py"
verified:
  by: "controller"
  at: "2026-09-10T15:59:52Z"
  method: "Test audit re-attestation: all 16 HTTP credential recovery scenarios retained across four budget/stage cases with per-scenario rollback and restored-state checks; focused recovery family passed. Prior evidence: Reviewed test_run_groups_api.py diff: three AWS readiness/ceiling tests now set explicit AWS models instead of inheriting operator dotenv payloads; assertions and credential retry behavior are unchanged. All three failures reproduced in isolation before repair; 8 focused AWS/readiness tests pass afterward. Prior evidence: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed."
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
read persisted refusal details. Subsequent ticks do not rescan that execution or
create blocked jobs.
The manual retry endpoint and eligibility reads recognize only this credential
subtype in addition to ordinary budget/count exhaustion; unrelated automatic
refusals remain excluded. Every manual attempt revalidates the original binding.

When no operator replacement can be created because of a credential, the endpoint
returns HTTP 409 with its actionable detail, and rolls back the request so the
same idempotency key can succeed after recovery. For a partially successful batch,
the refused source retains the credential diagnostic and manual eligibility.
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
`docs/testing/python-audit.md` (PY-R8).
