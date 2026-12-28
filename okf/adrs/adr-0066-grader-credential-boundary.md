---
type: adr
title: "ADR-0066: Grader credential boundary"
description: "Isolate raw judge credentials at the verifier boundary while keeping public run errors and grading outputs transparent."
resource: "services/api/src/ge_api/services/owner_trust.py"
tags: [adr, security, credentials, judge, verifier]
status: stable
timestamp: "2026-12-27"
sources:
  - "services/api/src/ge_api/services/owner_trust.py"
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/services/run_groups.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "services/api/src/ge_api/services/gate.py"
  - "services/api/src/ge_api/services/harbor_checks.py"
  - "services/api/src/ge_api/routers/harbor_checks.py"
  - "services/worker/src/ge_worker/service.py"
related:
  - "okf/adrs/adr-0040-cli-api-proxy.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/run-submission.md"
---

# ADR-0066: Grader credential boundary

## Decision

Keep public run errors (`last_error`) and succeeding-run grading outputs
(`criterion_results`, `TrialReward`, catalogued `artifacts/verifier/*`)
transparent, and isolate reusable judge credentials at the verifier boundary:

1. **Raw non-proxied judge credentials** (`OAUTH_SUBSCRIPTION`, non-gateway
   `API_KEY`, and public `API_PROXY` without a private Tailscale `tailnet_id`)
   are admitted only when the task is review-accepted (`ReviewState.ACCEPTED`),
   is a curated benchmark (`TaskVisibility.BENCHMARK`), or is owned by the
   submitter (`contributor_id == submitted_by`) with no unreviewed foreign
   ancestor along its fork lineage (`forked_from_digest` / `base_task_id`;
   missing or cyclic ancestors fail closed). There is no admin bypass.
2. **Gateway-routed BYOK API judges** (`own_key_judge_row` or task-default
   `API_KEY` routed through LiteLLM) and **private signed `API_PROXY`**
   credentials (`tailnet_id` set, routed through `/api/cli-proxy/{id}`) remain
   allowed on all runnable tasks.
3. **Host-side / VM-side verifier proxy (Phase 2):** moving gateway virtual
   keys and public `API_PROXY` client keys off the verifier container onto a
   per-verify host-side proxy is tracked separately as PR 2 so Phase 1 closes
   raw OAuth and raw key exposure immediately with zero bundle churn.

## Why not hide `last_error`

A scrubber or redacted `last_error` cannot stop attacker-controlled grader
code (`tests/test.sh`), which can also exfiltrate secrets through succeeding
grading outputs, shared job logs, and direct internet egress
(`network_mode = "public"`). Refusing raw credentials on unowned unreviewed
tasks closes all four channels without reversing the 2026-10-27 public
`last_error` ruling.

## Enforcement

- **API admission:** `raw_judge_credential_admitted_for_subject` and batched
  `raw_judge_credentials_admitted_for_subjects` (`owner_trust.py`, delegating
  owned unreviewed forks and drafts to `contributor_authored_lineage` /
  `contributor_authored_lineages` and the batched `_fork_lineages_trusted` CTE
  over `tasks.forked_from_digest` and `base_task_id`) and
  `is_raw_judge_credential` / `raw_judge_credential_refusal` (`credentials.py`)
  are enforced across every `CredentialRole.JUDGE` submission path on every
  lane (`docker`, `gke`, `gcpbatch`): `jobs.submit_task_job` (also covering run
  groups via lazy batched `subjects_admit_raw_judge` in
  `routers/run_groups.py._fan_out_group`, reruns, round completions, and
  campaigns), `team_submission.submit_team_jobs` and `submit_team_job` (through
  batched `require_judge_keys` in `_team_judge`), `jobs.retry_agent_job`,
  `jobs.retry_grading_job` (also covering additional gradings and run-group
  trial regrades), `run_group_retries._create_run_group_attempt_replacement`,
  `gate.enqueue_gate_run_idempotent`, and `harbor_checks.enqueue_harbor_checks`.
- **Harbor checks auto-pick:** when an unowned unreviewed task is pressed with
  no explicit `judge_credential_id`, Harbor checks skips auto-picking a raw
  judge credential from the saved checker pick so the press still runs with
  Oracle void; an explicit raw `judge_credential_id` is refused.
- **Saved task tokens:** on Docker, GKE and GCP Batch, `_task_secrets` applies
  the raw judge rule to required registry variables after removing names
  supplied by `start.sh`. A refusal ends the job with `credential_unusable`
  before the task token lookup. Gate jobs use the task or draft recorded
  in `ValidityGateRun`. Agent logins remain separate (TM-05).
- **Worker defense-in-depth:** before `resolve_job_credentials`,
  `ge_worker/service.py` re-checks `raw_judge_credential_admitted_for_job`
  (checking `DraftRevisionRun` before any base `task_id` so draft bytes never
  inherit `BENCHMARK` or `ACCEPTED` trust) and fails unstarted with
  `failure_reason="credential_unusable"`.
