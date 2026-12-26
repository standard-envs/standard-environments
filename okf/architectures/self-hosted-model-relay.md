---
type: architecture
title: "Self-Hosted Model Relay Architecture"
description: "How a user's own model server becomes a platform gateway deployment: the frp relay with allocated ports, the endpoint lifecycle (create, probe, register, certify, revoke), the run path for agent and judge, and the tables behind it."
resource: "services/api/src/ge_api/services/endpoints.py"
tags:
  - architecture
  - self-hosted
  - relay
  - frp
  - litellm
  - model-gateway
  - lm-studio
timestamp: "2026-10-11T01:40:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/endpoints.py"
  - "services/api/src/ge_api/services/endpoint_reads.py"
  - "services/api/src/ge_api/services/relay_slots.py"
  - "services/api/src/ge_api/services/relay_plugin.py"
  - "services/api/src/ge_api/db/tables/endpoints.py"
  - "packages/ge-core/src/ge_core/adapters/self_hosted_probe.py"
  - "packages/ge-core/src/ge_core/models/quantization.py"
  - "packages/ge-core/src/ge_core/adapters/self_hosted_judge.py"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - "services/worker/src/ge_worker/studio_admission.py"
  - "services/api/src/ge_api/services/studio_control.py"
  - "packages/ge-core/src/ge_core/models/load_settings.py"
  - "web/src/data/client.ts"
  - "services/worker/src/ge_worker/store.py"
  - "packages/ge-core/src/ge_core/harbor/lane_reservation.py"
verified:
  - by: "codex/harbor-analysis-protocol"
    at: "2026-10-12T15:58:49.041854+00:00"
    status: pass
    method: "Read analysis route reconstruction, registry proofs and frozen sampling readmission; actual endpoint admissions reproduce protocol mismatch and sampling incompatibility in both harness directions."
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "Attestation only (GE analyze, 2026-10-12): client.ts reads a trial's job_id; nothing here describes trial reads."
    method: "Dependency-only: searched the body for Analyze, trial and job_id: the hit is exclude_job_ids in the claim loop, unrelated. Not re-read otherwise."
    status: unknown
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): web/src/data/client.ts drops can_trust from the run-readiness wire schema; searched the body for run_readiness and can_trust, and it names neither. Earlier: Attestation only (shared task table, 2026-10-10): web/src/data/client.ts adds an optional run_readiness to the task read schema; nothing this note describes changed. Earlier: Regrade route, symlinks, messages (2026-10-10): an unchanged-judge regrade keeps a judge-only row, and a listed alias on a disconnected or unchecked endpoint is refused by naming the endpoint to refresh. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): web/src/data/client.ts's requestErrorDetail gains a Grading retry subject; nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): web/src/data/client.ts adds Repository to requestErrorDetail's subject union; nothing this note describes changed. Earlier: Attestation only (skill overlays, 2026-10-08): web/src/data/client.ts adds Skill overlay to requestErrorDetail's subject union; nothing this note describes changed. Earlier: PR 766 dial-back (2026-10-07): load verification checks model, context, lanes and variant only; the saved-request count cap and the revoke wipe of saved requests are gone. Earlier: PR 766 review round 2 (2026-10-07): unload cancels a waiting load; a live context or build change voids the judge certification; oversized reported integers read as unknown. Earlier: PR 766 review (2026-10-07): load progress verifies only a saved request. Earlier: PR 766 review round (2026-10-07): the load-settings paragraph says NUL is a validation error and that verification compares each requested optional setting with a usable status report. Earlier: Range sentence only (2026-10-07): the bullet says a row's setting applies only inside the range of context lengths that row states. Earlier: Compaction switch (2026-10-07): per-agent compaction settings, sent only as each agent's own setting and never as a context size. Earlier: Self-hosted reasoning (2026-10-06): added Reasoning per model (the registry row, the choices a server's style offers, the always-literal value, the gateway mapping and its measured table, the record), the new endpoint_models and job_gateway_routes columns in the table lists, and removed the stale sentence that a self-hosted trial resolves no configuration. Earlier: Self-hosted names (2026-10-06): added the Run path bullet on the model name a job carries, the alias as the route entry, and the live gateway measurement. Earlier: Registration race (2026-10-05, PR 730 review): one at a time only within a deadline-free refresh; a deadline-bound on-read reprobe keeps up to 8 in flight to fit its 4 s budget; separate refreshes and catalog syncs may overlap, covered by the saved-not-live acceptance. Earlier: Registration race (2026-10-05): refresh registers models one at a time, a 'saved to the database' 500 counts as registered, and refusal messages name display names, not aliases. Earlier: Refusal logging (2026-10-05, PR 729 review round 3): each log line names the deployment that failed (current or legacy alias); a refused model first seen in this refresh is removed, a refused existing or timed-out one hidden. Earlier: Refusal logging (2026-10-05, PR 729 review round 2): refused and timed-out models are described separately; a timeout is logged by alias alone, with no gateway text. Earlier: Refusal logging (2026-10-05): the refresh step now says a refused or timed-out model is logged by alias with the gateway's scrubbed error text before it is hidden and named in the 409. Earlier: Self-hosted sampling (2026-10-04): new Sampling per model section; the tables, refresh registration and admission passages name the sampling columns, the litellm_params values and the changed-sampling refusal. Earlier: PR 762 review round 8 (2026-10-07): every argument token the scrubber can replace is masked in a failed load's stored error, flag names included; the paragraph no longer says a flag's name stays. Earlier: PR 762 review round 6 (2026-10-07): a token that follows a bare flag is masked whatever its shape; the sentence on which argument tokens are masked says so. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Range sentence only (2026-10-07): the bullet says a row's setting applies only inside the range of context lengths that row states. Earlier: PR 762 review round 5 (2026-10-07): a masked value is any token not shaped like a flag name, so a value that starts with a dash is masked too. Earlier: PR 762 review round 3 (2026-10-07): the load form follows a refreshed report for the same model unless an edit is unsent. Earlier: PR 762 Gitar finding (2026-10-07): every maskable argument value is masked; the 32-value cap named in the previous entry is gone and an error too large to scrub within a work budget is replaced whole. Earlier: PR 762 review round 2 (2026-10-07): the argument text is read by the submitter and by an admin, not by the submitter only as the previous wording said. Earlier: Correction (2026-10-07): the whole error is scrubbed, as before this PR; the 65,536-character head named in the previous entry was removed because a key straddling the cut could show as a fragment. The cost is bounded by masking the 32 longest argument values. Earlier: PR 762 round 1 follow-up (2026-10-07): added the scrub's 65,536-character head and that the restamp reads the submitter's model through owned_alias_facts. Earlier: PR 762 review round 1 (2026-10-07): added that worker admission restamps a route's speed-only settings and lanes, and that a failed load's stored error masks argument values the server repeats. Earlier: Security check (2026-10-07): a refusal stored in last_error names a changed argument list by fingerprint; added that and the fingerprint's unkeyed limit. Earlier: Review fix (2026-10-07): extra arguments are read as text by the run's submitter only and published as a fingerprint everywhere else; replaced the sentence that said they were published like sampling. Earlier: Studio load settings (2026-10-07): added Load settings per model (the registry, the one status parser and what makes a report unusable, the per-model columns, the form prefill and the worker's automatic load, that every load request carries the argument list, the route freeze, the configuration key, the shared comparison and the retry and admission refusal), the new endpoint_models and job_gateway_routes columns in the table lists, and the prefill sentence under the Studio load UI; listed load_settings.py and web/src/data/client.ts as sources."
    method: "Attestation only (trust removal, 2026-10-11): web/src/data/client.ts drops can_trust from the run-readiness wire schema; searched the body for run_readiness and can_trust, and it names neither. Earlier: Shared task table (2026-10-10): searched the body for taskReadWireSchema, run_readiness and the task read; its only mention of data/client.ts is the relay wire field, which this diff does not touch. Not re-read otherwise. Earlier: Regrade route, symlinks, messages (2026-10-10): read the regrade and refusal sentences against _regrade_source_judge_route (jobs.py) and self_hosted_route_refusal (endpoints.py); the two silent-endpoint retry tests in test_self_hosted_run_api.py fail on the old text and pass after. The rest of the note was not re-read. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Skill overlays (2026-10-08): searched the note body for requestErrorDetail and request error subjects; it states none of them. Not re-read otherwise. Earlier: PR 766 dial-back (2026-10-07): read those sentences against verify_loaded_settings and begin_load in studio_control.py and revoke_endpoint in endpoints.py; the rest of the note was not re-read. Earlier: PR 766 review round 2 (2026-10-07): read the unload and served-model-change sentences against studio_control.unload (evict_job), studio_admission._served_facts and adapters/studio_control._stored_int, with the tests that failed first for each; the rest of the body was not re-read. Earlier: PR 766 review (2026-10-07): read the load-progress paragraph against studio_control.load_progress (only a saved request is verified) and test_progress_never_fails_a_model_nobody_saved_settings_for; the rest of the body was not re-read. Earlier: PR 766 review round (2026-10-07): read those two sentences against _no_nul and StudioLoadRequest in schemas.py and verify_loaded_settings in studio_control.py; the rest of the note was not re-read. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Studio settings 2026-10-07: read saved-request, load verification and admission reservation code against focused tests; browser MUSE save verified 128000 and NVIDIA load parity; MUSE trial made nine requests without context errors but timed out; then as before: Range sentence only (2026-10-07): read the 2026-10-06 compaction bullet against jobs._platform_gateway_intent (compaction_lands) and web offersCompaction; the rest of the body was not re-read. Earlier: Compaction switch (2026-10-07): read this note's compaction text against ge_core/harbor/compaction.py, the nine registry rows, jobs.py, local_runner.py, harbor_process.py and evaluation_config.py at this branch's head; the rest of the body was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read the new section and the two column lists against sampling.py (reasoning_choices, effective_sampling, gateway_defaults, sampling_drifted), tables/endpoints.py run_sampling, services/endpoints.py set_model_sampling and the refresh, evaluation_config.py, and the recorded results in .notes/plans/probes/2026-10-06-unsloth-reasoning/. The rest of the note was not re-read. Earlier: Self-hosted names (2026-10-06): read only that bullet against jobs._platform_gateway_intent, model_shapes.self_hosted_canonical_model, gateway_routes.entry_model and the probe result in .notes/plans/probes/2026-10-06-self-hosted-real-name/result.json; the rest of the note was not re-read. Earlier: Read _register_models' semaphore choice and REPROBE_WAIT; test_a_deadline_bound_reprobe_registers_a_full_catalog_in_budget red then green; test_a_refresh_registers_one_model_at_a_time still green. Earlier: Read the Refresh step against _register_models (_GATEWAY_CONCURRENCY = 1) and refresh_endpoint's message; live: 14 deployments registered serially at ~0.4 s each after concurrent refreshes failed; test_a_refresh_registers_one_model_at_a_time red then green. Earlier: Read the Refresh step against refresh_endpoint's refused/unconfirmed handling and _register_models (one() returns the failing name); test_a_refused_legacy_deployment_is_logged_under_its_own_name red then green. Earlier: Read the Refresh step against _register_models' two warning branches; the hanging-gateway test now asserts the timeout line, and fails when it is deleted. Earlier: Read the Refresh step against endpoints._register_models (logger.warning per refused/unconfirmed row) and LiteLlmProxyError.detail; test_a_refused_registration_logs_the_gateways_reason red then green. Earlier: Self-hosted sampling (2026-10-04): wrote the section against services/endpoints.py set_model_sampling, _register_models and self_hosted_route_refusal, db/tables/endpoints.py and gateway_routes.py, worker studio_admission.py _frozen_route_refusal, and the recorded probes under .notes/plans/probes/2026-10-04-studio-sampling. Earlier: OKF sweep (2026-10-02): read the topology diagram against adapters/ec2_lane.py (Ec2HarborRunner subclasses LocalHarborRunner) and adapters/local_runner.py gateway_runtime env delivery. Earlier: AWS Batch retired (2026-10-02): read against service.py admit() (no AWS ranked admission) and studio_admission.py; worker studio suites green. Earlier: Alias review round (2026-09-30): a retired name the gateway keeps is tracked as the legacy name or the rename is undone (_track_kept in endpoints.py); test_a_retired_name_the_gateway_keeps_stays_on_the_row_for_revoke and test_two_kept_names_undo_the_rename_and_retire_the_new_one red then green, test_a_refused_new_alias_keeps_the_old_names_and_deletes_nothing covers the existing rollback. Earlier: Self-hosted alias quant (2026-09-30): alias derivation row, diagram, endpoint_models columns (legacy_gateway_alias, reasoning_efforts, default_reasoning_effort), job_gateway_routes reasoning facts and the new Alias lifecycle section rewritten; read against self_hosted.py gateway_alias/alias_fits/legacy_gateway_alias, endpoints.py refresh_endpoint/_realias/_detach/_register_models/owned_alias_facts/endpoint_catalog, studio_admission.py _ALIAS_MATCH, migration 20260930_self_hosted_alias_quant; endpoint/self-hosted-run/studio suites red then green per behavior. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: PR 479 review rounds 1-3 (2026-09-23): the frozen-route check runs for every Studio-routed candidate from durable facts (not the process-local load registry), ignores a stale DISCONNECTED status under require_live=False, and sees a Studio-side reload because _refresh_lane_facts now persists the live gguf_variant (StudioStatus.gguf_variant); begin_load keeps a failed task exclusive until its flag clear lands; read against studio_admission.py, endpoints.py owned_alias_facts, studio_control.py (api and ge_core adapter). Earlier: ticket 440 (2026-09-23): the Studio load counts as dispatched before load_model is awaited so an uncertain outcome clears loaded flags, and first admission onto a worker-auto-loaded alias re-runs self_hosted_route_refusal (snapshot match, probe age skipped); read against studio_control.py begin_load, ge_core adapters/studio_control.py load_model, studio_admission.py studio_admission_for_tick, endpoints.py owned_alias_facts/self_hosted_route_refusal, run_group_retries.py. Earlier: CodeRabbit outside-diff finding on PR 430: corrected two passages this note got wrong after 423 -- submission refuses an unloaded alias only when the endpoint is not worker-loadable (every ServerKind but UNSLOTH_STUDIO), and studioLoadRefusal no longer blocks Launch on loaded:false, verified against self_hosted_route_refusal and harness-routing.ts. Earlier: 423: an unloaded (or staged, loaded=NULL) Studio target now loads itself at admission instead of blocking Run -- studio_admission_for_tick starts the load via the same begin_load/refresh_endpoint path the manual Load button uses, holds the job with a visible wait reason, protects an in-use endpoint from eviction, bounds a hung load at 15 minutes, and fails the job on a Studio load error; the web launcher and task workbench both offer \"Load and run\" with a row naming the model and any model it will swap out.; then as before: PR 419 r7 (head 6eecaf8b, 2026-09-16T22:41:31Z): dated and undated re-probe candidates share one rotation past the user's last-tried endpoint (Codex P2, one red-then-green test, one earlier test adapted to the rotation contract); API endpoint/self-hosted/roster/judge/catalog/studio suites 200 green; then as before: PR 419 r6 (head 5ab3bb5a, 2026-09-16T22:31:26Z): dated and undated re-probe candidates each take turns past the user's last-tried endpoint, and cursors of users idle past CATALOG_FRESH are pruned (Codex P2 x2, one red-then-green test each); API endpoint/self-hosted/roster/judge/catalog/studio suites 199 green; then as before: PR 419 r5 (head 3f479df7, 2026-09-16T22:19:34Z): undated endpoints rotate past a per-user cursor, the stale-candidate pass selects endpoint columns only (no model rows), and full re-registration is decided from the endpoint reloaded under the lock (Codex P2 x3, one red-then-green test each); API endpoint/self-hosted/roster/judge/catalog/studio suites 197 green; then as before: PR 419 r4 (head d986c766, 2026-09-16T22:10:07Z): the read deadline also bounds vanished-model gateway detaches, undated (failed) endpoints are probed after dated stale peers, an undated endpoint re-registers its whole catalog, and a probe dated by another refresh while waiting for the lock is kept rather than repeated (Codex P1 x1, P2 x3, one red-then-green test each); API endpoint/self-hosted/roster/judge/catalog/studio suites 194 green; then as before: PR 419 r3 (head 7f0e217f, 2026-09-16T21:56:28Z): one monotonic deadline bounds every remote stage of an on-read re-probe (resolver, secret store, probe, each gateway registration), the on-read path try-locks the endpoint, a refused or unconfirmed registration keeps its rows (unconfirmed hidden until re-registered) and restores the probe date instead of rolling back, and the backoff map prunes expired entries and clears successes (CodeRabbit Major x1, Codex P2 x2, one red-then-green test each); API endpoint/self-hosted/roster/judge/catalog/studio suites 190 green; then as before: PR 419 r2 (head fee28569, 2026-09-16T21:26:51Z): the on-read re-probe is bounded to 4 s per read with in-flight waiters, rollback on a refused registration, endpoint-local failures isolated, and change-only gateway registration (Codex P1 x4, P2 x1, one red-then-green test each); API endpoint/self-hosted/roster/judge/catalog/studio suites 178 green; then as before: endpoint re-probe on read (head 4588edea, 2026-09-16T21:08:54Z): the roster and judge routes re-probe a public endpoint whose probe aged past CATALOG_FRESH before building the self-hosted catalog, with a 2-minute per-process backoff after a failed attempt; relay endpoints untouched (three API tests red then green, endpoint/self-hosted/roster/judge suites 149 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone, runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3 addendum: the generic post-load refresh except now fails the job instead of stranding it loading (API test red then green); then as before: studio-load layer 3: lane-admission ceiling and worker exclude_job_ids wiring added, job.state ordering fix noted (worker suite + API self-hosted/studio-control suites red then green); then as before: PR 409 r3: terminal progress poll (loaded/failed/idle) does the final loaded/loadOptions refresh, and give-up wires endpoints.refresh (web tests red then green); then as before: studio-load layer 2: web unit/RTL suite (client, form, module, agent-selector, launcher, harness-routing) red then green per behavior, pnpm lint and type-check clean, no live probe; then as before: studio-load layer 1: added load/unload lifecycle step, process-local job registry noted; then as before: PR 401 r5: a superseded edit's reprobe is refused under the lock before mutating (API test red then green); then as before: PR 401 r4: update_endpoint returns an explicit routing-changed flag; a label-only edit never probes even when the endpoint is undated (API test red then green); then as before: PR 401 security review: a route change revokes judge certifications (API test red then green); then as before: PR 400 r3: probed model_format outranks a GGUF hint in the id; then as before: PR 401 r3: no-op edits do not reprobe, superseded edits skip cleanup, sweep locks and rechecks, null label 422 (four API tests red then green); then as before: harness admission row and shortcomings table updated for proof inheritance (2026-09-15); then as before: PR 401 r2: refused re-registration detaches, failed detaches enter the sweep, blank labels refused (three API tests red then green); then as before: automated-schema-check; unit and API suites; review-round fixes (validate-before-mutate, stale-deployment detach, lock refresh scope) added 2026-09-15, no new live probe run Earlier: PR 762 review round 8 (2026-10-07): read the paragraph against studio_control._sent_secrets and test_a_loads_secrets_are_its_key_and_every_maskable_argument_token. Earlier: PR 762 review round 6 (2026-10-07): read the sentence against studio_control._sent_secrets (after_bare_flag) and the position cases in test_studio_control_service.py. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Range sentence only (2026-10-07): read the 2026-10-06 compaction bullet against jobs._platform_gateway_intent (compaction_lands) and web offersCompaction; the rest of the body was not re-read. Earlier: PR 762 review round 5 (2026-10-07): read the sentence against studio_control._sent_secrets and _FLAG_NAME and the dash-value case in test_studio_control_service.py. Earlier: PR 762 review round 3 (2026-10-07): read the sentence against web components/studio-load-form.tsx (reportedFields, the seenReport and edited state) and its test; saw the form take a changed report after Refresh in a browser on servers from the worktree. Earlier: PR 762 Gitar finding (2026-10-07): read the sentence against studio_control._sent_secrets, _truncate_error, _SCRUB_BUDGET and the two tests in test_studio_control_service.py. Earlier: PR 762 review round 2 (2026-10-07): read the sentence against runs.viewer_owns and the submitter-or-admin guard on every route in routers/jobs.py that returns a job read. Earlier: Correction (2026-10-07): read the sentence against studio_control._sent_secrets, _MAX_MASKED_ARGUMENTS and _truncate_error, and test_a_loads_secrets_are_its_key_and_a_bounded_set_of_argument_values. Earlier: PR 762 round 1 follow-up (2026-10-07): read both sentences against studio_control._truncate_error and _SCRUB_WINDOW, and studio_admission._record_held_speed_settings. Earlier: PR 762 review round 1 (2026-10-07): read those sentences against studio_admission._record_held_speed_settings and its call in the admission loop, studio_control.begin_load's scrub set, scrubber.has_credential_shape, and the three worker tests added with them. Earlier: Security check (2026-10-07): read that sentence against load_settings.describe_load_setting and _fingerprint, endpoints.self_hosted_route_refusal, runs.run_read (last_error is unconditional) and the worker admission test. Earlier: Review fix (2026-10-07): read that passage against load_settings.published_load_settings, dataset_leaderboard._public_configuration and _progress_configuration, runs.run_read and the configuration projection in runs.py, with test_only_a_runs_submitter_reads_its_extra_arguments and the leaderboard test. Also read the comment-only edits to endpoints.py against the section. Earlier: Studio load settings (2026-10-07): read the new section, the two column lists and the load UI sentence against load_settings.py, studio_control.py and self_hosted_probe.py in ge-core, db/load_setting_columns.py, tables/endpoints.py and gateway_routes.py, services/endpoints.py (the refresh merge, owned_alias_facts, frozen_differences, self_hosted_route_refusal), services/studio_control.py load_options_for, services/jobs.py, evaluation_config.py, worker studio_admission.py and web studio-load-form.tsx with their tests. The rest of the note was not re-read."
    status: pass
  - by: "codex/harbor-analysis-review"
    at: "2026-10-12T14:47:12.731044+00:00"
    method: "Scoped check: read the legacy alias and retained route paragraphs against trial_analysis.enqueue_trial_analysis and jobs._retry_gateway_route; the analysis regression verifies self-hosted proof selection and retained alias. No endpoint or relay was contacted."
    status: pass
stale_after: "2027-09-10"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/schemas/agent-roster.md"
  - "okf/research/local-model-server-facts.md"
  - "okf/research/relay-and-tunnel-options.md"
  - "okf/runbooks/connect-self-hosted-server.md"
  - "okf/runbooks/relay-operations.md"
depends_on:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0006-self-hosted-endpoints-via-platform-relay.md"
supersedes: []
covers:
  - "services/api/src/ge_api/routers/endpoints.py"
  - "services/api/src/ge_api/services/endpoints.py"
  - "services/api/tests/test_endpoint_refresh_decisions.py"
  - "services/api/src/ge_api/services/relay*.py"
  - "packages/ge-core/src/ge_core/models/self_hosted.py"
  - "services/api/tests/test_endpoint_lifecycle_decisions.py"
  - "services/api/tests/test_endpoint_catalog_decisions.py"
---

# Self-Hosted Model Relay Architecture

## One path for every lane

```
user's machine: LM Studio :1234 ── frpc (downloaded; rendered frpc.toml) ──TLS──▶ frps (relay host, public :7000)
                                                                                    │ assigned port 2xxxx, bound on 127.0.0.1
platform LiteLLM ── deployment sh-<ep8>-<slug>[-<quant>] · api_base http://relay-internal:2xxxx/v1 ──▶ frps
harness container (Docker, GKE or GCP Batch lane) ── OPENAI_BASE_URL / ANTHROPIC_BASE_URL + virtual key ──▶ LiteLLM
verifier container (RewardKit judge) ── OPENAI_BASE_URL + the same virtual key ──▶ LiteLLM
```

The user never types a URL in relay mode. LiteLLM's upstream is always our
relay host, so the SSRF question collapses to the operator-typed endpoint
pattern the OpenRouter route already uses. Pasted-URL mode is the only place
user data becomes a fetch target, and it carries the public-HTTPS-only rule.

## Components

| Component | Where | Role |
|-----------|-------|------|
| Provider row `self-hosted` | `ge_cli_core/models/model_providers.py` | `AccessMode.USER_ENDPOINT`, live-enumerated catalog, run + judge surfaces, provider-route judge with prefix `openai`, admits `openai/sh-…` |
| Alias shapes | `ge_cli_core/models/model_shapes.py` | `SELF_HOSTED_ALIAS_PATTERN` (`sh-<endpoint8hex>-<slug>`), `SELF_HOSTED_JUDGE_ROUTE_PATTERN` (`openai/sh-…`) |
| Alias derivation | `ge_core/models/self_hosted.py` `gateway_alias`, `alias_fits`, `legacy_gateway_alias` | Slug is the lowercased model id with junk collapsed to `-`, then the row's effective quantization lowercased with `_` as `-` (dropped when unknown or when the id already ends in it). The slug is truncated first so the quant is never cut. A digest `sha256(model_id + "\0" + quant)[:8]` is appended only when another row already holds the readable name, so `unsloth/Qwen3.8-Flash-Next-GGUF` at `UD-IQ1_M` on endpoint `a08ef901` is `sh-a08ef901-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m`. `legacy_gateway_alias` keeps the pre-2026-09-30 derivation (`…-bf0e9c66`) to recognise rows named before it |
| Relay settings | `ge_core/config.py` `RelaySettings` | `public_host` (unset disables relay mode), `public_port`, `internal_host`, `port_range`, `plugin_token`, `tls_ca_file` (unset refuses relay registration) |
| Connector renderer | `ge_core/relay/connector_config.py` | Renders `frpc.toml` (TLS on with `trustedCaFile = "ge-relay-ca.pem"` and `serverName` = the public host, `loginFailExit`, `user` = first 8 hex of the endpoint id, `metadatas.token`, `localPort`, `remotePort`) and per-OS run commands |
| Release manifest | `ge_core/relay/release.py` + `infra/relay/frp-release.toml` | frp 0.71.0, six assets with sha256; the app renders download links from it |
| Plugin protocol | `ge_core/relay/plugin_protocol.py` | frp HTTP plugin request/response for `Login`, `NewProxy`, `CloseProxy`, `Ping` |
| Plugin route | `ge_api/routers/relay_plugin.py` → `services/relay_plugin.py` | `POST /relay/plugin/<token>`; constant-time token checks; decides every login and proxy |
| Slot allocator | `ge_api/services/relay_slots.py` | `SELECT … FOR UPDATE SKIP LOCKED` on the lowest free port in the configured range; release on revoke |
| Endpoint service | `ge_api/services/endpoints.py` | create (any number of live endpoints per user and no per-owner lock; a relay port is claimed by `allocate_slot`'s own `skip_locked` read, so concurrent creates take different ports), list (every live endpoint, no limit), read, revoke, refresh (probe + register), update (label, URL, token; re-probe on URL/token change), re-probe stale public endpoints beside a run-surface read (`GET /agents`, `GET /judges/models`) or when a stored verdict's reader asks (`POST /agents/reprobe`, a 204 with no body, STA-224; Dave, 2026-11-14: an endpoint that is off or not found is never a bottleneck): the read selects, from endpoint columns only, the caller's unrevoked public endpoints that are connected, carry no `probe_reason`, were probed over 30 minutes ago and hold no re-probe claim younger than `REPROBE_BACKOFF` (2 minutes), and hands one re-probe per endpoint to its `defer(fn, *args)` callback, which the routes set to `BackgroundTasks.add_task` so it starts after the response (`start_beside` in `db/background.py`); the read never probes or waits. A re-probe holds no database connection while it probes or waits (PR 1906: sixteen slow servers held the whole 10 + 5 pool): a short session takes the endpoint lock without waiting, checks the endpoint is still a candidate (`_reprobe_candidate`), reads its address and key reference, and claims it by setting `model_endpoints.probe_requested_at` in one `UPDATE` that matches only an unclaimed or expired row, committed before the probe (ticket 39: the read itself writes nothing, and no API process keeps re-probe state in memory); a re-probe whose `UPDATE` matches nothing ends there; the probe then runs with no session, and `_reprobe` ends its DNS lookup, key read and every request within half of `REPROBE_BACKOFF` (one minute), reading as `provider_timeout` when that passes; the deadline counts from when the claim was dated (`_claim_left`), and a claim that left no time skips the server call and leaves the endpoint as it was, releasing the claim so the next read retries, unless another write holds the endpoint, when the claim expires after `REPROBE_BACKOFF` as any does (PR 1906 security review: httpx's 10 s bounds each read, so a server sending a byte at a time held a probe and its socket without end); an owner's refresh, create and edit, which wait in the owner's own request, keep only the per-read bound; then the re-probe takes the process's one re-probe gate (`_reprobe_gate`, one per event loop), opens a fresh session, takes the lock again, checks again, and merges, registers and deletes in it, dating the catalog from when its probe began, not from the merge. The gate covers every gateway call of that merge, deletes included, so no two re-probes in a process write to the gateway at once, whichever reads started them; an owner's own refresh does not take it. A re-probe stands down when either check fails (dated fresh, edited or failed by another request), registers only changed rows, and is started at most once per endpoint per 2 minutes across every API process, a restarted one included, because the claim is on the row. A success clears the claim; a merge refused because another request holds the endpoint frees the claim if it takes the endpoint lock without waiting, so the next read may try at once, and otherwise leaves the claim to expire rather than wait on the row that request holds (PR 2354); a probe that died leaves it to expire by the same comparison, with no timer. A probe cannot outlive its claim; a re-probe still merging after 2 minutes can be started a second time, and that second one stands down at its merge when the first has dated the endpoint. A failed probe leaves the endpoint disconnected; a registration the gateway did not confirm restores the old date and stores `GATEWAY_UNCONFIRMED_REASON`; any other error stores `REPROBE_FAILED_REASON` ("the background re-check failed; refresh models") unless another write settled the endpoint first; in every case reads leave it alone until its owner refreshes it. Certify judge, catalog projection |
| Probe | `ge_core/adapters/self_hosted_probe.py` | Ordered `KIND_PROBES`; pinned-IP transport, no redirects, 2 MiB cap; a model id is kept to 2,600 bytes, reported name, build, format and effort text to 100 ASCII characters (`MAX_REPORTED_TEXT` in `ge_core/models/quantization.py`, 2026-11-28, beside the GGUF vocabulary parser the probe and the API tables share), and a model's copied settings and effort facts to 32,768 (over it the model is marked and cannot launch); `/v1/messages` dialect check; safe llama.cpp build facts from `/v1/models`, `/props`, and `/slots` |
| Judge certification | `ge_core/adapters/self_hosted_judge.py` | The exact RewardKit-shaped request through the gateway under a scoped, immediately revoked key |
| LiteLLM client | `ge_core/adapters/litellm_proxy.py` | `add_model` / `delete_model` (`store_model_in_db`), `mint_scoped_key` |
| Harness admission | `ge_core/harbor/harness_registry.py` | `self_hosted_smoke_proven` per harness from a retained self-hosted proof or, since 2026-09-15, a platform-gateway proof of the same protocol; `self_hosted_plan(harnesses, alias)` |
| Web | `web/src/modules/self-hosted-servers/`, `web/src/lib/harness-routing.ts` | Settings module; launcher grouping; judge picker driven by `credential_required` and `judge_route_prefix`; `web/src/components/studio-load-form.tsx` renders Studio load/unload on both surfaces (studio-load layer 2) |

## Tables (migration `144a1b2c3d4e`, judge column `144b1c2d3e4f`)

- `model_endpoints` — `endpoint_id`, `user_id`, `label`, `access`
  (`relay` | `public_url`), `server_kind`, `public_url`,
  `connector_secret_ref`, `upstream_key_secret_ref`, `anthropic_dialect`,
  `status` (`pending` | `connected` | `disconnected` | `revoked`),
  `last_seen_at`, `relay_run_id`, `last_probe_at`, `probe_reason`,
  `probe_requested_at`, `created_at`, `revoked_at`. `relay_run_id` is the frp
  run id of the connector currently holding the proxy, so a replaced connector's
  plugin operations are ignored. `probe_reason` is why the last probe failed and
  is cleared on a success. `probe_requested_at` is when a read's background
  re-probe last claimed the endpoint (see the Endpoint service row). Checks: relay rows have no URL and public rows have
  one; public URLs are `https://`; revoked rows carry `revoked_at`. Secrets
  are references only. `studio_load_expires_at` reserves the endpoint during a
  load; worker admission waits until it clears or expires after a crashed process.
- `relay_slots` — `port` (primary key), `endpoint_id` (nullable,
  `ON DELETE CASCADE`), `assigned_at`, `released_at`; partial unique index on
  live assignments. Deleting an endpoint deletes its slot row rather than
  freeing it, and `ensure_slots` re-inserts the port on the next allocation,
  so the range is restored lazily rather than at delete time.
- `endpoint_models` — `(endpoint_id, model_id)`, `display_name`,
  `gateway_alias` (unique, regex-checked), `legacy_gateway_alias` (unique,
  regex-checked; the pre-quant name a moved row keeps registered), tri-state
  `supports_tools` / `supports_vision` / `supports_reasoning`,
  `reasoning_efforts` (the tiers the server stated; null is unknown, kept
  last-known like `supports_reasoning`) and `default_reasoning_effort`,
  `reasoning_style` and `reasoning_always_on` (how the server says the template
  switches reasoning; see Reasoning per model),
  `context_length`, `loaded`, `requested_load_options` (the explicit Studio load
  preference, retained on failure separately from observed facts; a validated
  upstream request document replayed whole, never queried into by SQL),
  `model_format`, `quantization`, `quantization_unrecognized` (the server stated a
  build the vocabulary rejects; the effective build is then unknown), `declared_quantization` (owner-typed when
  the server advertises none; a probed value wins; runs pin the effective
  one), `sampling_temperature`, `sampling_top_p`, `sampling_top_k` (the owner's
  sampling, null for the server's default; see Sampling per model),
  `sampling_reasoning` (the owner's `on` or `off`; null reads as `on` for a
  model with a choice),
  `training_context_length`,
  `parameter_count`, `size_bytes`, `parallel_slots`, `speculative_decoding`,
  `load_cache_type_kv`, `load_speculative_type`, `load_gpu_memory_mode` and
  `load_llama_extra_args` (what the model's last Studio load reported; see Load
  settings per model),
  `server_build`,
  `judge_certified_at`, `judge_certification_reason`, `seen_at`,
  `disappeared_at`, `gateway_detached_at`. `gateway_detached_at` is null
  until the gateway confirmed the deployment is gone; a null on a
  disappeared or revoked row means the delete is retried.
- `job_gateway_routes` freezes `model_quantization` and
  `judge_model_quantization` beside the aliases. `model_context_length` and
  `judge_model_context_length` freeze independently and survive retries; admission refuses drift of either known
  window. For a self-hosted agent
  model, it also freezes `model_supports_reasoning` and `model_default_reasoning_effort`, which
  both retry paths copy and `RunRead.model_reasoning` projects, and the model's
  sampling and reasoning (`model_sampling_temperature`, `model_sampling_top_p`,
  `model_sampling_top_k`, `model_sampling_reasoning`, and the same four under
  `judge_model_sampling_`), which `RunRead.model_sampling` projects, and a
  Studio model's load settings and lanes (`model_load_cache_type_kv`,
  `model_load_speculative_type`, `model_load_gpu_memory_mode`,
  `model_load_llama_extra_args`, `model_parallel_slots`). A retry is
  refused when the live alias now points at a different quantization, the model's
  sampling differs from the frozen one, or its KV cache type or extra arguments
  do. A regrade that switches to a
  self-hosted judge gets a judge-only row (ticket 445, `_regrade_judge_route`):
  `model` and `judge_model` are both the judge alias, so admission waits on the
  judge's endpoint alone and the agent's model need not be loaded to grade. Since
  2026-10-10 a regrade keeping its judge does the same (`_regrade_source_judge_route`),
  and a credentialed judge carries no route at all. When an alias is still listed but
  its endpoint is disconnected or its probe is older than `CATALOG_FRESH`,
  `self_hosted_route_refusal` names that endpoint and asks for a refresh, instead
  of saying the model is no longer served. That message reaches agent retries
  (`retry-agent`), regrades (`retry-grading`) and run-group retries on every lane;
  the worker's launch-time check passes `require_live=False` and never shows it.
- The `job_submissions` env CHECK admits `REWARDKIT_JUDGE = openai/sh-…`
  alongside the OpenRouter shape (`ge_api/db/job_env_sql.py`).

### Alias lifecycle (2026-09-30)

A first sighting derives the alias from the probed quant. On every refresh a
row whose alias no longer fits its `(model_id, effective quant)` is re-aliased:
the new name is registered, then the old deployment is deleted. A row keeps its
name while it still fits, so a freed base never renames a row whose build did
not change. The rename waits while an unreleased `job_gateway_routes` row names
the old alias as `model` or `judge_model`, or an unreleased team seat's
`plugin_run_gateway_routes` row names it, because a key is scoped to it
(`_aliases_held`). Reloading a previous variant derives its previous alias again. A legacy row
(`gateway_alias == legacy_gateway_alias(...)`) moves on its first refresh and,
for the same build, keeps the old name in `legacy_gateway_alias`, registered
beside the new one with its judge certification intact. `owned_alias_facts` and
`JOB_MODEL_SERVED`, which Studio admission reads, accept either column, so frozen retries,
run-group relaunches and `REWARDKIT_JUDGE` values keep resolving. A later build
change clears the legacy name and deletes its deployment under the same guard;
detach, revoke and the sweep delete both names. A retired name the gateway
fails to delete stays on the row as its legacy name, so revoke still deletes it;
with that slot taken the rename is undone and the next refresh repeats it
(`_track_kept`). Trial payloads, smoke proofs, spend and grading
rows are never rewritten.

## Endpoint lifecycle

1. **Create (relay)** — mint a connector token, store it behind a reference,
   allocate the lowest free slot, return the rendered `frpc.toml`, run
   commands, and digest-checked download list. Shown once. Status `pending`.
   **Create (public URL)** — `validate_public_base_url`; status `pending`.
2. **Connect** — `frps` calls the plugin: `Login` (token must match a live
   endpoint), `NewProxy` (must be `tcp`, exactly the allocated port, proxy
   name `<user>.models` or bare `models`) → `connected`; `CloseProxy` →
   `disconnected`. `Login` authenticates the connector. A bound `Ping` or a valid
   `NewProxy` renews `last_seen_at`. The control worker's deadline consumer
   (`relay_lapses` in `services/relay_lapses.py`) sets a connected relay to
   `disconnected` when its heartbeat is absent or older than `RELAY_LIVE` (three
   minutes), waking at the earliest connected relay's deadline and sleeping with no
   timer when none are connected (woken on commit by `queue:relay-lapses` on
   `ge_worker_queues` when a relay transitions to `connected`). It locks the silent
   relays in `endpoint_id` order, the order a stored-verdict rebuild share-locks the
   lapsed relays it read, so the two queue instead of deadlocking (STA-391). Its
   timestamp marks that disconnect as a lapse, so a heartbeat from the owning
   connector can restore it. A bind, close, probe that sets status, or revoke clears the lapse timestamp.
   The owner's Vault list reads live displays through Zero. Revocation deletes
   the display in the source transaction. **Show revoked** reads the owner's
   history over REST on click and shows the count once loaded. A successful Revoke
   adds its response to open history. The lapse commit changes the displayed status. A connected relay reads "seen recently".
   A disconnect records the last heartbeat for display, and a normal `Ping`
   updates only the endpoint source row. REST fallback re-reads on the owner's
   `endpoints:<user>` notice ([live events](live-events.md)). Recovery before the
   deadline consumer runs sends that notice when a bound `Ping` or valid
   `NewProxy` makes the relay live again.
3. **Refresh** — resolve the target (relay: `internal_host:port`; public:
   re-resolve, all addresses public), run the probe, upsert
   `endpoint_models`, register each model on LiteLLM
   (`model_name` = alias, `litellm_params.model = openai/<model_id>`,
   `api_base = <target>/v1`, `api_key` = upstream token or `"none"`,
   `drop_params = true`, costs `0.0`, the owner's sampling values when set,
   `model_info` tagged with user and endpoint) through `POST /model/update`, falling back to `/model/new` only
   when the update is refused with a 400 or 404 and `GET /model/info` lists no row with that id; delete models that
   disappeared. Within one refresh, models register one at a
   time (`_GATEWAY_CONCURRENCY = 1`): each gateway write reloads that pod's whole
   router, and overlapping reloads made LiteLLM report saved models as not live.
   The background re-probe registers the same way; its earlier 4 s on-read budget
   with 8 in flight timed out a 12-model Studio catalog on every read
   (2026-11-13/14), so its rows never registered. Separate
   refreshes and catalog syncs can still overlap; LiteLLM's "Model update was saved
   to the database, but …" 500 counts as registered, since the write is durable and
   every pod reloads on its own interval. A refusal message names models by their display
   name, never the internal alias. A model the gateway refuses is logged by alias with the
   gateway's own error text (scrubbed and capped at 300 characters,
   `LiteLlmProxyError.detail`); one whose call times out
   is logged by alias alone, since there is no response. Each log line names the
   deployment that failed, the current alias or the legacy one. A refused model
   first seen in this refresh is removed; a refused existing one, and any
   timed-out one, is hidden (`disappeared_at`). All are named in the refresh's 409. Every endpoint mutation whose 409 commits partial state (`endpoints.refresh`, `endpoints.revoke`, and `endpoints.setSampling` in `web/src/data/hooks.ts`) invalidates private metadata in `finally` so the UI re-reads the updated server list even on refusal. `last_probe_at` dates the catalog, so only a successful probe
   writes it; a failure clears it to null and records `probe_reason` instead,
   which drops the endpoint off the run surface rather than certifying a
   model list nobody observed. A probe whose connector was replaced while it
   ran is discarded the same way, with reason `connector_replaced`.
   A llama.cpp server is enriched from `/props`, including when Unsloth Studio
   identifies as vLLM and advertises multiple cached models. `model_alias`
   selects the loaded row; only safe derived fields such as `GGUF` and
   `UD-IQ1_M` are stored, and the local filesystem path is discarded. `/props`
   also supplies chat-template capabilities, parallel slots, and the llama.cpp
   build; `/slots` reports whether speculative decoding is active. A GGUF row
   without an exact quantization remains visible in settings but is excluded
   from run catalogs and rejected by submission. Unsloth Studio's own
   `/v1/models` carries `quant`, `loaded`, and a `task` for speech models
   (excluded), so a Studio tunnel with its token needs no runtime-port tunnel;
   `/v1/status` enriches the loaded row (slots, context, build, speculative).
   **Declare** (`PATCH …/models/{alias}`, `declared_quantization`) records the
   owner's quantization for a row the server did not describe; it must fit
   the same GGUF vocabulary the probe accepts, is refused (409) when the row
   is positively non-GGUF (`mlx`/`safetensors` format or id), a later probed
   value replaces it, and changing the effective quantization revokes the
   judge certification like any served-model change. A build the server states
   and the vocabulary rejects (a catalog `ftype` or `quant`, or Studio's
   `/v1/status` `gguf_variant`) is stored as `quantization_unrecognized` with no
   build, on every server kind: the model's effective build is unknown, a
   declaration made earlier (kept as typed) does not stand in for it, the launch,
   the judge submission, a judge regrade and a judge certification are refused as an
   unknown build (also for a marked row whose format is unknown, unless it is
   positively non-GGUF), and a standing judge certification is voided when the
   effective build, the refusal mark or another served fact changes, on the API refresh
   as on the worker's (`served_facts` compares the effective build and the mark, never the
   raw reported build, so a server starting to report the build the owner declared keeps
   the certificate, while a model left unknown that becomes refused loses it). A report that
   states nothing, or only blanks (a `gguf_variant` empty after stripping included), leaves
   the mark and the stored build alone, and a
   recognized build clears it. **Declare** after the server stated the build is the
   owner's conscious override: it clears the mark so the declaration stands in, and
   clearing a declaration while the row holds a rejected digest marks it again. A route edit drops the mark, every stored format and build (the owner's declaration stays) and every judge certification; a refresh that
   finds a different server (`kind_changed`: a positively identified kind unlike the
   last one confirmed, `confirmed_server_kind`, which a route edit clears and `_lock` re-reads, so a
   refresh that waited sees the committed one; a row stored as generic before the column existed
   holds `openai_compatible` there, set by migration `c4a7e2d9b136`, so its first identification
   counts as a change, while a row with none confirmed, new, only ever read as generic or after a
   route edit, takes its first identification as no change) drops the mark, the
   digest, the stored format and build and every judge certification on every stored model (a
   build the new server states is kept), those the new server no longer lists included; without
   a kind change a certification is voided only when that model's served facts, effective build or refusal change.
   Every detector reads as `openai_compatible` when its own route fails (llama.cpp's
   `/props`, Studio's `/v1/status`, vLLM's `/version`), so a generic read is never a
   swap and `server_kind` alone is not judged: llama.cpp, generic, then Studio is a swap
   from llama.cpp, so Studio does not inherit its mark; a real swap to a server
   that reads only as generic keeps the old mark and format, which errs toward refusing.
   The row keeps `rejected_quantization_digest`, the SHA-256 of the rejected text
   (fixed size whatever the server sends, a recognized build clears it, a silent report
   leaves it): a rejected report with the same digest on a row declared since leaves the
   override standing, one with a different digest marks the row again and voids the
   override and the certificate, on the refresh and the Studio merge alike (the merge reads
   the status's raw `gguf_variant`, so a non-string is a rejected report as in the probe; a
   mark on a known mlx or safetensors model refuses and voids nothing); when a catalog
   states both a rejected `ftype` and a rejected `quant` the digest covers both, so a
   change in either marks again (a rejected `ftype` is hashed whole, so a changed suffix
   after ` - ` shows), and a recognized `/props` folder name never clears a
   rejected catalog build, in the same response or a later refresh whose catalog states
   nothing (`quantization_from_folder` on the probe result); the format the old server stated is not carried
   onto a new one, so a model that was mlx and now states a rejected GGUF build is marked
   (`rejection_state` in `ge_core/models/quantization.py`). llama.cpp's
   own spellings of a build are read as it (`all F32` as `F32`, `IQ3_S mix` as
   `IQ3_M`, `MXFP4 MoE` as `MXFP4_MOE`, a `(guessed) ` prefix dropped); the
   endpoint read carries the mark as `quantization_unrecognized` so the web UI offers
   Declare for it. The worker's live status
   refresh does the same when it records a new context, native context or build
   (`StudioLaneFacts.served_facts` in `ge_api/db/tables/endpoints.py`, applied by the
   worker through `EndpointModel.apply_studio_lane_status`); a lane change alone does
   not, since the judge grades the same. Studio-reported context and lanes above
   PostgreSQL's 32-bit integer are read as unknown, as the catalog probe reads them.
4. **Certify judge** — mint a key scoped to the alias, send the
   RewardKit-shaped request (strict `{verdict, reason}` schema,
   `reasoning_effort: "medium"`, no `max_tokens`), revoke the key, record
   pass or the upstream's reason.
5. **Edit** — `PATCH /settings/endpoints/{id}` changes label, public URL
   (public-URL endpoints only), and/or the token in place, without revoking.
   A URL or token change clears `last_probe_at` and re-probes after commit,
   re-upserting LiteLLM deployments at the new `api_base`/`api_key`; a
   label-only edit does not probe. The old token ref is destroyed only after
   the row commits. Refused (409) for a revoked row, a relay endpoint's
   public URL, or a blank label; an empty body is 422. Every input is
   validated before any row or secret changes. When the re-probe fails, or
   the gateway refuses the re-registration, the old deployments are
   detached so nothing keeps serving the pre-edit `api_base`/`api_key`; a
   detach the gateway refuses hides the row (`disappeared_at`) and the
   pending-detach sweep retries it on the next mutation, under the endpoint's
   lock with a recheck so a refresh that re-registered the alias wins. An edit
   that changes no routing (same URL, clearing an absent token) keeps the dated
   catalog and does not probe; an edit superseded by a newer one skips its
   cleanup, and its reprobe is refused under the endpoint lock before it can touch
   status or the catalog. `label: null` is 422 like `public_url: null`. A routing change also
   clears every judge certification on the endpoint: a certified judge was
   proven against the old route, not the new server behind it.
6. **Revoke** — delete every LiteLLM deployment, release the slot, delete
   the secrets, status `revoked`; the row stays for receipts. Revocation
   proceeds when the gateway is unreachable: the deployments stay marked
   undetached (`gateway_detached_at IS NULL`) and are retried on the user's
   next endpoint mutation, because revocation must not depend on a healthy
   third party. It still refuses when no gateway is configured at all, since
   nothing would ever retry. A released port is held out of the pool for
   `RELAY_LIVE` (3 minutes, the heartbeat window) so the next registration
   cannot be handed a port whose old tunnel is still established.
6. **Load / unload (Unsloth Studio only, layer 1 of 3, 2026-09-15)** —
   `POST …/models/{alias}/load` guards `server_kind == unsloth_studio`,
   not revoked, and refuses a second load in flight (409); it fires
   `POST /v1/load` in a background `asyncio.Task` tracked locally by endpoint id,
   because Studio's `/v1/load` blocks server-side until
   the model is resident. On completion it opens a fresh session and calls
   `refresh_endpoint`, the same probe-and-register path as a manual refresh,
   so `loaded`, `parallel_slots`, `context_length`, and quantization update
   from the server's own `/v1/status`. `studio_load_jobs` stores the request identity,
   alias, model, start time, outcome and scrubbed error for both API and worker;
   its `loaded` outcome records that request's result, while `endpoint_models.loaded`
   records current observed residency. A loading row with an expired or absent lease
   reads as interrupted; a new request can replace it under the request fence.
   A worker-started failure fails at most one queued job; its consumer is recorded
   with that job's failure, without removing the page's outcome. A page-started
   failure does not fail a queued job; a later load replaces the old outcome.
   A verified live read can show a model as loaded after a failed request; the
   stored outcome and observed residency are unchanged by that read.
   `GET …/load-progress` reads the stored outcome and live wait text, with the numbers (`phase`, bytes, fraction) read from
   Studio's `/v1/load-progress` at the moment of the request and stored nowhere: Studio has
   no progress push and samples only when asked, so nothing reads it on a clock, and a
   request to Studio that fails leaves the job `loading` with no numbers. A load without a
   stored job is reported from Studio's own `/v1/load-progress` and `/v1/status`.
   Since STA-85 (2026-12-01), this route masks the endpoint's key and every saved load
   argument token in the error it shows when either read fails or when Studio reports
   settings other than the saved ones, and `POST …/unload` masks the key in Studio's error.
   Both use `begin_load`'s `_truncate_error`. Before that, a Studio that repeated the key in
   its error showed the key to the browser.
   <!-- Review finding declined (PR 3090 r1): dated notes are this bundle's convention on main;
   the "timeless language" line is a plugin checklist, not a repo rule. -->
   The page hears a load start and end through committed `studio_load_jobs` writes,
   the endpoint's lease and the `loaded` flag, each sending the
   `endpoints:` event (2026-11-07). While a load runs and its tab is visible, the load form
   reads this route again 2 s after each reply (Studio exposes progress only as a snapshot),
   so the line keeps moving. `POST …/unload` sends `POST /v1/unload` then
   refreshes the same way, and cancels a load of that endpoint still waiting
   for running trials, which would otherwise send `/v1/load` once they drain; the
   retirement also marks every alias not loaded and advances the lane-fact fence in its
   own transaction (`evict_job(clear_loaded=True)`), because the cancelled task then finds
   no row to clear them and a failed probe would leave them stale; a revoke retires the
   row without that clear. When the model has saved load options
   (`requested_load_options`; the worker loads with `remember=False` and never
   writes them), a failed job whose live Studio reports an argument list that was
   unreadable (control characters, or over the budget) stays failed, not loaded. A
   load task is cancelled only by a committed row fact (its row gone, replaced or
   revoked, or its lease changed): a lost change listener or a failed read cancels
   nothing, and a failed read is read again with failure-only backoff that a wake
   cuts short, until the task finishes, its lease lapsed included. A load whose
   lease lapsed before its verification started, or whose verification succeeded but
   whose lease lapsed before it takes the endpoint lock, ends interrupted: the row
   stays `loading`, its lease and the loaded flags are cleared, and admission ignores
   it and starts a fresh load. A verification that started and then failed or timed
   out is still recorded failed with its error past the lease, and a lapse after the
   lock is taken can still commit loaded. Shutdown (the API `stop_loads`, the worker
   `close()`) also awaits evicted or replaced tasks still cleaning up. Each Studio
   call has one total deadline of `STUDIO_LOAD_TIMEOUT_SECONDS` (600 s), DNS lookup and key
   read included, because httpx's timeout bounds each read only (2026-11-21, PR 2499 parity:
   a server sending a byte at a time held a load task past its lease): the load task's
   deadline starts after its wait for running trials and covers the DNS lookup, key read
   and `/v1/load`, and the post-load probe (`endpoints.probe_now`) and `/v1/status` then get the rest
   of the lease (at least its 120 s margin), so a slow load still finishes and its Studio reads
   end inside its lease, failing with "Studio did not finish answering within N seconds",
   N the time that call allowed, otherwise; unload's covers the endpoint read, `/v1/unload` and the probe
   after it (run under the endpoint's lock), a probe past it answering that Studio
   unloaded the model. The gateway writes after either probe (`refresh_endpoint` with
   `prior_probe`) run outside the deadline, so a slow gateway can hold the task past its
   lease, as cut they would leave a deployment the
   catalog rolled back; a load probes before it takes the endpoint lock, so a load probe (like a background re-probe's) older than
   another refresh committed meanwhile, successful or failed, is dropped (`ProbeSuperseded`) and the
   newer outcome stands; `probed_at` dates every committed probe, failed ones included, because a
   failure clears `last_probe_at`, and a relay reconnect dates it too, so a probe read through the
   old connector yields; a refresh never moves `probed_at` back, and one whose probe a reconnect
   overtook records `connector_replaced`. The refresh re-reads the relay row with `FOR UPDATE`, so a
   later reconnect waits for its commit, re-reads the row under that lock and then voids the
   catalog. The plugin re-reads the row under that lock before deciding Login, bind, heartbeat
   or close. A close from a replaced connector checks the latest committed run. Bind, heartbeat
   and close date their writes after the lock wait, and a bind never moves `probed_at` back past
   a refresh that dated it later, so a probe that started before either is older.
   A load superseded into an endpoint with no catalog
   fails with "model loaded, but a newer refresh left the endpoint without models"; an unload
   superseded by a reconnect answers with the voided endpoint (it holds the lock from before its
   probe, so only a reconnect, which takes the row lock but skips the endpoint's advisory lock,
   can land in between; a route edit is refused
   by the load's routing check). The progress route's reads are each bounded by the probe's
   `PROBE_TIMEOUT_SECONDS` (10 s) since the page asks every 2 s: an untracked read answers
   502 when it passes, and a tracked load's read answers still loading with no numbers.
   Unload's wait for the endpoint lock has no deadline: only the owner's own refresh, create or
   edit holds it that long, keeping the per-read bound PR 2499 chose for those requests. `EndpointModelRead.load_options` prefills the
   launcher from the model's own probed columns (`training_context_length`,
   `context_length`, `parallel_slots`, quantization, `speculative_decoding`,
   `server_build`); it is null for every other server kind. `load_options.requested`
   carries the owner's saved load request from `endpoint_models.requested_load_options`.
   These preferences are stored before loading and never overwrite observed facts.
   Manual loads wait for running trials on the endpoint. A shared job/route event or
   endpoint-specific model event triggers a new use check; listener loss prevents
   waiting while still busy, and the existing 900 s deadline ends with a final use
   check. After refresh commits, the load verifies model identity, context length,
   lanes and requested GGUF variant against live Studio status; a mismatch fails the
   load with requested and actual values and clears loaded flags. The same check applies after process-local load
   tracking is lost. This applies to all Unsloth models. The background
   job's state flips to `loaded` only once that post-load refresh commits
   (or, on a partial gateway refusal, once the partial rows commit) --
   never before, so a progress read never reports `loaded` against a still-
   stale endpoint row (Codex finding, PR 409). An unexpected refresh crash
   fails the job instead of stranding it `loading` forever ("model loaded
   but the endpoint refresh failed: `<exc>`"); a commit failure inside the
   partial-refusal branch itself is caught the same way, not just the
   outer crash path (PR 410 review round 1, finding 7). Since ticket 440 the
   load counts as dispatched once the request body validates, before
   `load_model` is awaited: a dropped connection or malformed reply after
   Studio took the request still clears every alias's `loaded` flag on that
   endpoint (`_clear_loaded_flags`), so an evicted alias never keeps reading
   loaded until the next live status probe.
7. **Lane admission (layer 3 of 3, ticket 415, 2026-09-16)** -- a Studio or
   bare-llama.cpp endpoint's probed `parallel_slots` (valid only while
   `loaded` is true) is the hard ceiling on concurrent trials. Submission
   (`ge_api/services/jobs.py` `_platform_gateway_intent`,
   `_gateway_judge_intent`, `ge_api/services/endpoints.py`
   `self_hosted_route_refusal`) always accepts and queues; since ticket 423
   it refuses an unloaded alias only when the endpoint is not worker-loadable
   ("load the model on `<label>` before launching"), which is every
   `ServerKind` but `UNSLOTH_STUDIO`. An unloaded Studio alias queues and the
   worker loads it. Since ticket 440 (PR 479), a job admitted onto any Studio
   alias first re-runs `self_hosted_route_refusal` with
   `require_snapshot_match=True` (the retry path's check) and
   `require_live=False` (the worker's live status refresh stands in for both
   probe age and connection status; a revoked endpoint is still excluded).
   The decision reads the database, not the worker's process-local load
   registry, so a restarted worker, a sibling worker, or a reload from
   Studio's own UI is judged the same; the live refresh also persists the
   active context length, native context length and `gguf_variant` into the model row, so a Studio-side
   reload to another build is visible; a stated `gguf_variant` outside the reviewed GGUF
   vocabulary is stored as an unknown build (null) with `quantization_unrecognized` set,
   as the probe stores it (see Declare), so admission refuses the model and a judge
   certification is voided, while a status naming no build keeps the stored one
   (Codex review, 2026-11-28; `ge_core/models/quantization.py`). A changed quantization, changed sampling
   or a cleared judge certification fails the job, non-retryable, naming the
   alias and both values. A failed load's task keeps its endpoint exclusive
   until its flag clear has landed (`begin_load`). The worker (`ge_worker/studio_admission.py`)
   reads each PENDING job's self-hosted aliases off `job_gateway_routes`
   (`model`, `judge_model`) and a team's off its seats' routes (`JOB_MODELS`;
   [a team's lanes](run-submission.md#studio-lane-admission-ticket-415-layer-3-of-3-2026-09-16)), sums `n_concurrent_trials` already reserved on
   RUNNING jobs touching the same endpoint(s), and admits oldest-first up
   to the remaining lanes -- the rest stay PENDING (`store.claim`'s
   `exclude_job_ids`, wired into the local/remote claim loop). An admitted job's own `n_concurrent_trials`
   never exceeds `min(requested, trial_count, remaining lanes,
   `RunnerSettings.n_concurrent_trials`)`, stamped onto its
   `harbor_job_config` at claim time. Only `ServerKind.UNSLOTH_STUDIO` and
   `ServerKind.LLAMACPP` carry a lane ceiling at all; every other kind's
   `parallel_slots` stays null forever and is never gated. **PR 410 review
   round 1** (seven Codex findings, all fixed): before judging candidates
   on the first admission pass, endpoints with a pending lane-bearing candidate get a live
   `/v1/status` refresh (the stored `loaded`/`parallel_slots` facts are
   stale the moment the principal edits Studio's own UI), throttled to once
   per endpoint per `STUDIO_LANE_REFRESH_SECONDS` (30s) and best-effort
   (unreachable keeps the stored facts, logs once). The endpoint row stores when the
   worker last reached a check, including a failed or cut check, so a restart keeps the
   same window; a timestamp-only write sends no page change notice. A dispatched load
   that fails, a successful API refresh, a certification change to facts the worker can
   overwrite, or a route/source change advances `studio_loaded_facts_version` without
   clearing the last-attempt timestamp. After Studio I/O, an unlocked endpoint records
   the attempt; the worker applies its facts only if the version is unchanged. A locked endpoint
   remains due. Neither housekeeping field wakes endpoint pages.
   The first pass uses one 30 s window for every due endpoint's DNS lookup, key read
   and `/v1/status`; later settling and load passes do not probe again in that tick
   (2026-11-21, PR 2499 parity: the refresh runs under the admission lock, and a
   server dripping bytes under the 10 s per-read bound held every tenant's tick); an
   endpoint the pass did not finish keeps its stored facts and, like every endpoint
   checked, is stamped when its check ended unless publication is skipped; one it
   never reached is due again next tick. A throttle expiring mid-tick waits for the next tick.
   The pass reaches the least recently refreshed endpoint first,
   so one that holds the window cannot keep the others from being reached. A RUNNING job with no
   `n_concurrent_trials` stamp (a legacy row) is charged `min(trial_count,
   ceiling)`, not zero. A RUNNING row holding no execution slot -- a stray
   `terminal_status` (ingestion retry) or a GCP Batch quota-wait with no
   Batch job yet -- is excluded from what counts as used. The admission
   candidate query shares its readiness predicate with `store.claim`
   (`ge_worker/store.py` `claim_readiness_conditions`), so a job still
   waiting on its image build is invisible to admission, never charged, and
   never blocks a ready sibling. `n_concurrent_trials` is excluded from the
   duplicate-submission intent compare (`ge_api/services/jobs.py`
   `_fanout_config`) and stripped by every retry/clone site
   (`ge_core/harbor/lane_reservation.py` `strip_lane_reservation`), so the
   worker's own claim-time stamp can never make an identical retry read as
   changed intent or hand a reduced concurrency down to a new physical job.

### Lifecycle decision unit tests

`test_endpoint_lifecycle_decisions.py` covers create/read/edit/revoke and detach decisions, synthetic resolver and probe results, re-probe claim/merge/failure handling, and frozen-route refusal messages. It records the exact requested owner, row, statement and lock calls, and session closure before probing. It uses local fakes only; it does not establish PostgreSQL locking or actual gateway or network behavior.

## Run path

- A target whose `provider_model_id` is a self-hosted alias resolves to the
  platform gateway. The alias must belong to one of the caller's connected
  endpoints (`owned_alias_facts`) and the harness must hold a self-hosted
  proof (`registry.self_hosted_plan`). Protocol per harness comes from the
  proof registry (Goose, Codex, qwen-coder, aider, pi, trae → OpenAI-compatible;
  Claude Code → Anthropic-compatible, translated by LiteLLM).
- The alias only picks the model on the launch form and names its gateway entry.
  Since 2026-10-06 the job, its Harbor config, the trial and every table carry the
  model's own name, `self-hosted/<model id as the server reports it>`
  (`self_hosted_canonical_model` in `model_shapes.py`; a character outside
  `[A-Za-z0-9._:/-]` becomes `-`). `job_gateway_routes.model` holds that name and
  `deployment_alias` holds the alias; the job's key is minted for the name and served
  from the alias entry (`aliases` on the key), so it cannot ask for the alias. Measured
  on the shared gateway 2026-10-06
  (`.notes/plans/probes/2026-10-06-self-hosted-real-name/`): both protocols answer
  200 under the name and 403 under the alias. `self-hosted/` is no provider's
  namespace, so a server cannot claim a platform model's name. The web shows that
  name as the bare model (`displayModelName` in `web/src/lib/self-hosted.ts` keeps the
  last segment of the server's model id, so `self-hosted/unsloth/<model>` reads `<model>`,
  and so does a codex run's routed `openai/self-hosted/unsloth/<model>`;
  `EntityChip` and the run tables apply it, the full name stays in the badge title). The
  completed-runs table names a run's model and quant once and keeps its frozen sampling and
  load settings behind an arrow in the Model cell; stored
  values, keys, URLs and exports keep it whole. Code that needs the
  entry reads `JobGatewayRoute.entry_model` (`coalesce(deployment_alias, model)`),
  which also resolves a route admitted before the change, whose model is the alias.
  Whether a route is self-hosted is decided from that entry too (the owner-keys spend
  rule, the run page, round completion), so one rule covers both shapes.
- Since 2026-10-06 the route's frozen context length sets when the agent compacts; the
  length itself is never sent. When the
  launch's compaction switch is on (the default), the agent's registry row states a
  compaction setting, and the route's context length is inside the range that row
  states, the route records `compaction` true and the agent is told to compact at 90%
  of that length, in its own setting. Outside that range the agent is sent nothing and
  the form shows no switch for it. Before this the length reached
  nothing, and an agent that did not know the model assumed its own window (Claude Code
  200,000, litellm-based agents 1,000,000) and ran into the server's limit.
  `run-submission.md` "Compaction switch" has the rules.
- `REWARDKIT_JUDGE = openai/<alias>` is accepted only for a certified alias
  and only on a gateway-routed job; since STA-101 the worker mints the verifier
  a judge-only key for it, and the verifier receives `OPENAI_BASE_URL` plus that
  key (`local_runner._credential_channels`) while the agent's key never lists the
  alias (STA-143 removed the `extra_models` path that served older routes).
- The roster (`/agents`) publishes `routing.self_hosted_smoke_proven` and
  `self_hosted_models` (state `gateway_proven`, choices = aliases) per
  harness; `/judges/models` lists the `self-hosted` source with certified
  aliases only, `credential_required: false`, `judge_route_prefix: "openai"`.

## Status of the live evidence (2026-09-02)

The whole chain below the harness ran for real on one Linux box: the API
with relay settings, LiteLLM 1.97.0 with `store_model_in_db` and its own
Postgres database, frps 0.71.0 (digest-verified) with the plugin route,
frpc 0.71.0 with the rendered `frpc.toml`, and LM Studio at
`127.0.0.1:1234` serving `qwen/qwen3.8-27b`.

The aliases below are what actually ran. The digest suffix was 4 hex at the
time and 8 hex from review round six (`sh-695e164a-qwen-qwen3.8-27b-401ffb2c`).
Since 2026-09-30 the alias names the build instead: LM Studio's quant is not
parsed, so the same model on the same endpoint is `sh-695e164a-qwen-qwen3.8-27b`,
and a row named earlier keeps its hashed name registered as its legacy alias.
Copy the current form, not the recorded one.

| Step | Result |
|------|--------|
| `POST /settings/endpoints` (relay, port 1234) | `201`, slot `20000`, connector for six platforms, `frpc.toml` rendered |
| frpc login + `NewProxy` | plugin accepted; status `pending` → `connected`, `last_seen_at` set |
| `POST …/refresh` through `127.0.0.1:20000` | `server_kind: lmstudio`, `anthropic_dialect: true`, three LLMs with tools/vision/reasoning/context/loaded facts, embedding model excluded |
| LiteLLM `/model/info` | three `sh-06773e82-…` deployments, `api_base http://127.0.0.1:20000/v1`, `drop_params: true`, costs `0.0` |
| chat completion via a model-scoped virtual key | `200`, `model: sh-06773e82-qwen-qwen3.8-27b-401f`, usage reported |
| certify judge, unloadable model (`meta/muse-glimmer`) | not certified: `the gateway answered HTTP 400: … Failed to load model "meta/muse-glimmer"` |
| certify judge, loaded `qwen/qwen3.8-27b` | certified: `exact RewardKit-shaped structured output parsed`; `/judges/models` lists the alias under `self-hosted` |

Four defects surfaced only live and are fixed in the same change: frps
nests `user`/`metas` under `user` for `NewProxy`, `CloseProxy`, and `Ping`
(Login is flat); LiteLLM renders a missing model on `/model/delete` as
`{"error": {"message": …}}`, not `{"detail": …}`; LM Studio lists one key
per downloaded build (GGUF and MLX share it), which the parser now merges;
and a `max_tokens` cap on the certification call failed thinking models
that pinned RewardKit (no cap, `reasoning_effort: medium`) would grade
with.

Harness canary (same box, later the same day, Docker Engine 29 + Harbor
0.21.0). The command in current alias form:

```bash
se registry smoke-gateway --task <ace-diy>/tasks/4 --harness goose \
  --model sh-695e164a-qwen-qwen3.8-27b-401ffb2c \
  --judge sh-695e164a-qwen-qwen3.8-27b-401ffb2c
```

The `--judge` flag (added for this run) sets `REWARDKIT_JUDGE=openai/<alias>`
so the verifier grades through the same gateway alias.

| Step | Result |
|------|--------|
| goose 1.48.0 in `ace-diy-env:0.1.0`, `OPENAI_BASE_URL http://<host>:4000/v1` | one chat completion through LiteLLM to the relay to LM Studio; 7,440-byte `answer.md` written |
| verifier (`ace-diy-grader:0.1.0`, RewardKit) | five judge calls through `openai/sh-695e164a-qwen-qwen3.8-27b-401f`; `reward 0.375` (3 of 8 criteria, hurdle gate passed) |
| trial `912ffa89-4966-4e9f-aa51-9a201fb26bd6` | `exception_info: null`; 4 min 46 s wall clock; proof retained in `registry/gateway-smokes.json` with `provider: self-hosted` |
| `GET /agents` after the proof | `goose.routing.self_hosted_smoke_proven: true`; claude-code and codex still `false` |
| two more runs, same task and model | `c8d13f4e…` reward 0.625 and `e1230fb4…` reward 0.875 (7 of 8); the spread is the model's, the pipeline held |
| `--record-dir jobs/ace-diy --record-tag real-goose-lmstudio-qwen-relay` | all three jobs recorded under `jobs/ace-diy/2026-09-02__real-goose-lmstudio-qwen-relay/<start>` with `PROVENANCE.md`; the harbor-datasets repo's `bin/jobs-index` regenerates `jobs/INDEX.md` and lists them as `real` goose rows |

(Historical 2026-09-02 canary above ran before `smoke-gateway` required
`reward == 1.0` and positive agent tokens; `--judge` is no longer the
self-hosted proof gate.)

Two operating facts from the canary: LiteLLM must listen on an address the
task containers can route to (the LAN address, not loopback), and the judge
lane needs no credential because the verifier reaches the alias through
`OPENAI_BASE_URL` under the run's key. The remaining harnesses (claude-code,
codex, qwen-coder, aider, trae, pi) are still unproven and stay off the
self-hosted roster until their own canary is retained.

## Unsloth Studio live evidence (2026-09-10)

Unsloth Studio's stable UI port `8888` returned `401` from `/v1/models`
without a Studio token. Its loaded llama.cpp runtime on port `61279` returned
the OpenAI model catalog without authentication. A separate Cloudflare tunnel
to that runtime registered as a tokenless public endpoint, exposed
`unsloth/Qwen3.8-Flash-Next-GGUF`, and passed the exact RewardKit-shaped judge
certification through the platform gateway. The server reported GGUF
`UD-IQ1_M`, 128,512 runtime context, 262,144 training context,
176,943,899,520 parameters, and 74,527,731,200 bytes. The runtime port is
process-specific. Four 128,512-token slots had speculative decoding enabled;
the chat template advertised tool calls, parallel tool calls, preserved
reasoning, and reasoning-effort support. The quick-tunnel setup must be
refreshed after a model reload.

## Studio load/unload UI (2026-09-15, studio-load layer 2)

`EndpointModelRead.load_options` (layer 1) maps to `EndpointModel.loadOptions`
in `web/src/data/client.ts`, non-null only for `unsloth_studio`. The shared
`ModelSettingsForm` combines `ModelSamplingForm` and the load editor, and renders
wherever a model's `loadOptions` is non-null: the settings card
(`self-hosted-servers/module.tsx`, per model row), the run launcher
(`agent-selector.tsx`, inline under the model picker for a chosen self-hosted
target), and team setup (`team-model-settings.tsx` inside `team-planner.tsx`,
once per selected alias across seats and judge outside `start.sh` mode, keeping
state across seat and task switches and verifying Studio saves and alias
refreshes before creating a new batch). Context length and lanes are never defaulted by the client — the
form prefills from `loadOptions.requested`, then observed context and lanes,
otherwise the field starts empty and required.
The module action registry gained `endpoints.load` / `endpoints.unload` /
`endpoints.loadProgress`, self-scoped (`null` capability) like the other
endpoint writes; `useVault` implements them against `loadStudioModel` /
`unloadStudioModel` / `studioLoadProgress`, invalidating the endpoint list on
load and unload; because `endpoints.load` returns while Studio is still
loading, the terminal progress read (`loaded`, `failed`, or `idle`) performs
the final refresh of `loaded`/`loadOptions`, and the form calls the endpoint
refresh when a read a change notice started gives up after repeated transport
failures; a read the 2 s sample started keeps the load running for up to two minutes
instead. The form
re-reads progress on each `endpoints:` live event and, while its tab is visible
and a load runs, 2 s after each reply.

Terminal progress carries the job outcome and no model alias. The launcher
reconciles by stable endpoint and model ID using the refreshed active REST list
or a single owner-checked endpoint detail read when Zero supplies the list.
The same detail supplies the judge certification when Run applied the settings.
The editor keeps the endpoint and model ID when the current owner's feed publishes
an alias change during a save. It clears the binding when the owner or selection
changes, the endpoint is revoked, or the model leaves the feed.
The standalone control awaits reconciliation and reports a verification error
if the completed model settings cannot be read.

Two scope notes from the layer-2 build: the agent roster's self-hosted catalog
(`AgentRosterEntry.selfHostedModels`, `AgentCatalogModel`) carries no
`load_options` field — it is a materially different wire shape from
`EndpointModelRead` — so the launcher cross-references the chosen alias
against the vault's `endpoints` resource (`findStudioLoadModel` in
`web/src/lib/self-hosted.ts`) rather than reading load state off the roster
entry directly. The settings form compares its requested configuration with
saved and observed values; Run awaits its save before creating a submission. Since
ticket 423 `studioLoadRefusal` (`web/src/lib/harness-routing.ts`) no longer
blocks Launch on `loaded: false`: it blocks only on unresolved endpoints and
on a manual load already in flight. An unloaded Studio target instead raises a
`studioLoadNotices` line naming what will load and what it swaps out, and the
button reads "Load and run". An untouched form with unknown load values still
uses worker auto-load; edited fields must validate before Run. Requested settings
are persisted per model; the worker never records its fallback as user intent.
Optional fields use `loadOptions.settings` from the last observed load when no
explicit saved request exists; a saved empty value clears that setting.

## Sampling per model (2026-10-04)

A model's owner sets temperature, top-p and top-k for runs on it
(`PUT …/models/{alias}/sampling`, `set_model_sampling`). The fields are the rows
of `SAMPLING_FIELDS` in `ge_core/models/sampling.py`: each row states its type,
range and the gateway protocols that carry it, and every model read returns the
rows (`sampling_fields`), so the web renders them without naming a field. A value
is stored in one typed column per field;
a new field is a registry row plus a migration.

The values go into the deployment's `litellm_params`, which LiteLLM sends when a
request carries none. Measured on 2026-10-04 against Unsloth Studio through the
platform gateway (LiteLLM 1.97.0), reading llama-server's `/slots` after each
request:

| Request | What llama-server ran |
| --- | --- |
| Deployment 0.33 / 0.77 / top-k 7, request has none | 0.33 / 0.77 / 7 |
| Same deployment, request sends 0.21 / 0.66 / 9 | the request's values |
| Anthropic route (`/v1/messages`), value from any source | temperature and top-p as sent, top-k 0 |
| `/model/update` with a value removed | the stored `litellm_params` no longer hold it |

A sampling flag given to Studio at load (`llama_extra_args`) does not reach a
request sent through Studio's API. Studio puts its own values on each request
(temperature 1.0, top-k 0, top-p 1.0, min-p 0.01 for the model measured), so
sampling is set per request and never at load.

Three rules keep the recorded value the one that ran:

- Submission freezes on `job_gateway_routes` the values the route's protocol
  carries (`carried_sampling`: a Claude Code run does not record top-k), both
  retry paths copy them, and `self_hosted_route_refusal` with
  `require_snapshot_match` refuses a retry or a queued job once the model's
  carried values differ, as it does for quantization. A regrade's judge-only
  route freezes the judge model's values the same way.
- `set_model_sampling` returns at once when the values equal the stored ones
  (no gateway call), refuses a change while a job using the model as agent or
  judge is pending or running, registers with the gateway before it keeps the
  value, and voids the judge certification when the values change. When the
  gateway does not confirm the registration it may still have applied it, so the
  old value stays stored and the row is hidden (`disappeared_at`) until a refresh
  registers the stored values again; no run can record them in between.
- A submission, a retry and a regrade read the model's values under the same
  per-endpoint advisory lock a change takes (`_hold_sampling`, held until the
  transaction ends), so a job cannot freeze values a concurrent change replaces,
  and the change sees the job when it counts unfinished runs. They take it shared
  and the change takes it alone, so a launch waits for a change and never for another
  launch. A team or a group retry can use several endpoints in any order: with the
  exclusive lock, two of them in opposite order could deadlock (PR 4645).
- A ported agent that sends its own sampling is handed the run's instead. Its
  `CustomAgentBinding.run_sampling_fields` row (EnterpriseBench and APEX SWE,
  both a built-in temperature of 0.1) makes submission write
  `sampling_<field>` into `agents[].kwargs`, and the runner admits those
  against the registry (`ge_core/harbor/sampling_kwargs.py`). The tuple is part
  of the agent's source identity (`custom_agent_source_sha256`, declaration
  schema 4).
- Top-k is capped at 2147483647, the largest value its INTEGER columns hold, so
  a larger one is a validation refusal and never a database error.

A self-hosted judge's deployment samples the grading calls, so its values are
frozen too, in `job_gateway_routes.judge_model_sampling_*` (`judge_sampling`,
on the OpenAI protocol the verifier uses), copied by both retry paths, compared
by `self_hosted_route_refusal` and returned as `JobSubmissionRead.judge_model_sampling`.

Not covered: top-k for Anthropic-protocol agents. A run group's comparison
fingerprint hashes the frozen model and judge sampling when set
(`execution_snapshot`), so groups sampled differently are separate cohorts.

## Reasoning per model (2026-10-06)

Reasoning is one more row of `SAMPLING_FIELDS`, a choice field named `reasoning`
with the values `on` and `off`, so it is stored, registered, frozen on the run's
route, checked on a retry and shown in the settings form by the same code as
sampling. Three things differ from a number.

Which values a model offers comes from its server. The Studio probe stores
`reasoning_style` and `reasoning_always_on` from `/v1/status` beside
`supports_reasoning` (kept last-known, as Studio states them only for the loaded
model). `reasoning_choices` returns `on` and `off` when the server reports
reasoning and a style listed in `REASONING_STYLES`, `on` alone when the template
cannot switch, and nothing otherwise; a model read lists the field only with those
values, and `set_model_sampling` refuses a value the model does not offer. Studio
names a style even for a model it says does not reason, so `supports_reasoning`
must be true.

The value is always a literal. `EndpointModel.run_sampling` adds `on` for a model
with a choice whose owner set none, and that mapping is what a model read returns,
what the gateway entry is registered with and what a route freezes. The entry
sends the value explicitly, so a recorded value never depends on a template's own
default. A refresh that first learns a model's style re-registers its entry and
keeps a judge certification, because the model serves as before.

`gateway_defaults` maps the value through `REASONING_STYLES`: style
`enable_thinking` becomes `extra_body.chat_template_kwargs.enable_thinking` in
`litellm_params`. Measured on 2026-10-06 against Unsloth Studio through the
platform gateway, counting output tokens of one short answer (4 without thinking,
over 200 with):

| Where the value is set | OpenAI route | Anthropic route |
| --- | --- | --- |
| Entry default `chat_template_kwargs.enable_thinking: false`, request has no field | off | off |
| Entry default `reasoning_effort: "none"` | thinks | off |
| Entry default `thinking: {type: disabled}` | thinks | thinks |
| Entry default off, request sends `reasoning_effort` (OpenAI) or `thinking` enabled (Anthropic) | off | off |
| Entry default off, request sends its own `chat_template_kwargs` on | thinks | not applicable |
| Plain entry, request sends `reasoning_effort` low or high (OpenAI) or `thinking` disabled (Anthropic) | thinks | thinks |

So the entry decides on both protocols, and only a request on the OpenAI route
that sends its own `chat_template_kwargs` overrides it. The recorded bodies are in
`.notes/plans/probes/2026-10-06-unsloth-reasoning/`.

A single agent's explicit effort takes precedence over the frozen thinking setting
in the evaluation record ([ADR-0068](../adrs/adr-0068-reasoning-effort-on-every-gateway-route.md)).
Without an explicit effort, the record carries the frozen literal as its `reasoning_effort`
(`evaluation_config` takes it from the route's frozen values and leaves it out of
`model_parameters`), where a self-hosted run recorded `provider_default` before.
A route frozen before this change has no reasoning value and ran with the
template's default, thinking on for the model measured. `sampling_drifted`
therefore lets its retry through while the model is `on` and refuses it once the
owner chose `off`, so a retry never runs without thinking under a record that
says `provider_default`.

Not covered: a style with effort levels (`enable_thinking_effort`) and a plain
llama.cpp server, whose `/props` does not say how its template switches thinking.
Those models list no reasoning field and record `provider_default` until a row is
added to `REASONING_STYLES` from a live measurement. A self-hosted judge's
reasoning is frozen with its sampling, but the record's judge effort is unchanged.

## Load settings per model (2026-10-07)

An Unsloth Studio load takes four optional settings beside context length, lanes
and variant: KV cache type, speculative decoding mode, GPU memory mode and extra
`llama-server` arguments. `LOAD_SETTINGS` in `ge_core/models/load_settings.py`
holds one row per setting: its name, the key `POST /v1/load` takes, the key
`GET /v1/status` reports it under (`llama_extra_args` goes in and comes back as
`requested_llama_extra_args`), whether it is text or a token list, and whether it
defines a run's configuration. The next setting is a row, a column on each of the
two tables and a field on the load request; `test_load_setting_columns.py` fails
until all three exist.

What a model row holds is what the server reported, never what a form sent.
`reported_load_settings` is the one parser of a status body. The endpoint probe
(`_enrich_unsloth_status`) and the worker's live status read (`studio_control.status`)
both call it and report settings for the active model only. A refresh writes them
to that model's `load_` columns as they stand, so a setting the server no longer
reports is cleared, and every other row keeps what its own last load reported. A
report whose argument list holds a control character is unusable as a whole and the
row keeps what it had: Postgres refuses a NUL in text, and the worker stores these
inside a tick every user's jobs share. A model whose settings, reasoning style and
effort facts serialize past 32,768 UTF-8 bytes (`MAX_COPIED_SETTINGS_BYTES`, because
every job route copies them) is listed with its build; the probe clears its settings,
style, efforts and default effort and marks the row (`copied_over_budget`), and a
launch on it is refused (`OVER_COPIED_BUDGET_REFUSAL`) until a refresh finds it within
the budget, so no run records stale smaller settings. A row stored before the budget
and over it is refused the same way (`_alias_facts`). A judge carries the mark too:
`_gateway_judge_intent` refuses a marked judge at submission and on a regrade
switch, and `self_hosted_route_refusal`, which retry and the worker's Studio
admission share, refuses one beside an in-budget model; both ask the one pure
`judge_admission_refusal` (a known build, then certified, then the budget, since
certifying an unknown build is refused), so the order
and messages match. Only Studio reports settings, so a refresh that finds the endpoint
under another kind clears the row's settings
and mark, since no later probe could replace them; the worker's status read
(`studio_control.status`) still treats an over-budget report as unusable. The
columns sit outside the served facts, so a changed setting neither re-registers
the gateway entry nor voids a judge certification.

Every load the platform does reads the row. `load_options_for` returns the
settings as `load_options.settings`, from which the load form fills its four
boxes, and the worker's automatic load (`_auto_load_options`) sends them with
context length, lanes and variant. The form stays mounted across an endpoint
refresh, so when a refresh reports other values for the same model (a reload in
Studio's own screen, a value the server normalized) it takes them for all seven
fields, unless the owner has an edit they have not sent; pressing Load sends the
edit, and the next report is followed again. Before this change the form kept the four only
in its own state and the automatic load sent three fields, so a model the platform
reloaded came up without the rest. A stored argument the server refuses fails the
job with the server's message; nothing retries without it. That message lands in
the run's `last_error`, so `begin_load` masks any argument token the server repeats
in it the way it masks the endpoint's key: every token, and the part after `=` in
one. Nothing reads which token is a flag, since a key can be shaped like one and sit
anywhere in the list, so a long flag such as `--lora-scaled` is masked with the
rest and the server's own words around it stay. The scrubber masks only a token
long and varied enough to replace safely, so a short one such as `1` stays.
The whole error is scrubbed before its 2,000-character cut, for every value the
scrubber can replace (`_sent_secrets`). Each one is another pass over text the server
sizes, so `_truncate_error` has a budget of 32 passes over a 2 MiB body: an error
past it is replaced by a fixed sentence, never cut before scrubbing and never shown
unscrubbed. The endpoint's key alone is always inside the budget. Every load request
carries `llama_extra_args`, an empty list when the model has none: Studio keeps the
previous load's arguments on a reload that leaves the list out (measured 2026-10-07,
`okf/research/local-model-server-facts.md`), so until this change a cleared box in
the load form cleared nothing. A failed save is shown as loaded only when the live
report matches every optional field the request sent; an omitted argument report
counts as an empty list, while unrequested text settings do not affect recovery.

A run records them. Submission freezes the model's settings and its lanes on the
job's route (`model_load_` columns and `model_parallel_slots`), both retry paths
copy them, and `JobSubmissionRead` and `RunRead` return them as `model_load_settings` and
`model_parallel_slots`. KV cache type and extra arguments can change a model's
answers, so those two are part of the run's configuration: `evaluation_config`
writes them under `model_load_settings`, a key that is absent when the load set
neither, which leaves the digest of every earlier run and of every run without
them where it was. The run-group fingerprint's frozen build takes the same two.
Speculative decoding mode, GPU memory mode and lanes change speed only: they are
recorded and shown and split no round. A run can start after its model was reloaded
with other speed settings, so when the worker admits a job it restamps the route's
speed-only settings and lanes with what the model holds then
(`_record_held_speed_settings`, which reads the submitter's own model through
`owned_alias_facts` as the frozen-route check does), on every self-hosted route it admits; the
round-defining two are left as frozen, since admission has just shown them equal.

`frozen_differences` in `services/endpoints.py` is the one comparison of what a
route froze with what its model would freeze now: variant, context length, each
sampling field, each load setting and lanes. `self_hosted_route_refusal` renders
its retry and admission refusals from it. A queued run or a retry is refused when
the model's KV cache type or extra arguments differ from the route's, naming both
values; the worker stores that text in the run's `last_error`, which anyone who sees
the run reads, so `describe_load_setting` names an argument list by the same
fingerprint. The fingerprint is unkeyed: someone who guesses a whole argument list
can confirm the guess against it, and a keyed one would need a secret the app does
not hold. A route that holds neither ran with neither, a route from before these
columns included, so it is refused once its model reports one; the rule that an
unrecorded value has nothing to reproduce still covers variant and context length.
Affected lanes: every lane a self-hosted run can take, since the check runs at
retry and at worker admission before a lane is chosen.

Extra arguments are compared as the server reports them: the same options in
another order, or a default typed out, are another configuration. Their text is
read by the run's submitter and by an admin, the pair `viewer_owns` gives every
owner-only field to. The values come from the server's status, so a
key or a path typed in Studio's own screen would otherwise be copied to pages a
visitor can read: `published_load_settings` turns an argument list into
`sha256:` and twelve hex digits, and the leaderboard's configurations, a run's
`evaluation_configurations` and `RunRead.model_load_settings` for anyone but the
submitter carry that fingerprint. Two rounds that differ in arguments still show
as two. The load form says so beside the box. Settings are recorded for Unsloth Studio only, the
one server kind whose loads the platform controls; a run on LM Studio, llama.cpp,
Ollama or vLLM records none. A run graded by a self-hosted judge joins no round,
so a judge's load settings are not recorded.

## Known shortcomings and follow-ups (2026-09-02)

Recorded with the principal's direction to document now and fix later.

| Shortcoming | Why it stands | Follow-up |
|---|---|---|
| The platform LiteLLM re-resolves a pasted public hostname on every call, after our checks (Devin, PR 201). | The gateway owns the model calls; it has no per-deployment pinned-IP transport. | The gateway host's egress policy is the control (R34 amended, `relay-operations.md`). Longer term: a gateway-less direct route for self-hosted servers, so the platform never fetches a user URL; or a patch to our self-hosted, open-source LiteLLM adding pinned egress per deployment. |
| Anthropic-dialect agents reach the server through the gateway's translation to OpenAI chat, even when the server answers `/v1/messages` natively (LM Studio, Ollama). | One deployment per model; LiteLLM picks deployments by name, not dialect. | A second deployment per model registered as an Anthropic provider, selected for Anthropic-dialect agents; or the direct route above. |
| An ambiguous create commit (server committed, client saw an error) keeps the secret material rather than destroying it; a failed post-revoke delete keeps the refs on the revoked row. | Destroying material on an unknown outcome could break a committed endpoint. | Pending deletions are retried by the gateway cleanup (2026-12-07, STA-576) and on the user's next endpoint mutation (`sweep_pending_secret_deletions`); orphans from an ambiguous create are deleted at the next start of a worker outside a local environment. |
| Only goose was proven on a self-hosted model, and that proof was never committed. | Superseded 2026-09-15: a platform-gateway proof now admits self-hosted aliases; every gateway-proven harness is admitted. | Keep `smoke-gateway --judge` as evidence for a harness whose self-hosted run misbehaves; it is no longer the gate. |
| The Anthropic-dialect chip is inferred from a 400/422 on an empty `POST /v1/messages`, verified for LM Studio only. | Ollama and vLLM statuses unverified. | Verify per server and replace the inference with per-kind facts. |
| Self-hosted spend provenance is derived from the alias prefix. | No provenance column yet. | A `CostRecord` provenance column (ticket 142 invariant). |
| Assigned relay ports and the loopback gateway URL are unauthenticated plaintext on the host (frps proxies raw TCP; the master key travels over `http://127.0.0.1`). | frps has no per-port auth; the hosts are platform-owned. | Host obligation in `relay-operations.md`: platform services only, TLS between hosts if split. Longer term, a per-port token at the gateway hop. |

## Evidence status — 2026-09-05

Endpoint registration and relay routing have source implementations. Dated probes
and smokes above prove their exact tested combinations, not universal harness or
model compatibility. This documentation pass did not contact a relay or model.
Use the [harness registry contract](harbor-harness-matrix.md) for current admission
and the [threat model](security-threat-model.md) for required controls that remain
unproven, including serving-path egress treatment.

## Shared registration isolation — 2026-09-10

CheaperInference exact-model rows and self-hosted deployments share LiteLLM's
database but not lifecycle ownership. Provider catalog retirement selects only
rows tagged `ge_platform_provider=cheaperinference`; endpoint detach continues
to select its existing self-hosted provenance fields. Focused sync tests prove
that stale provider cleanup does not delete unrelated registrations.

Trial transcript metadata retains the API task name for the trial header, including self-hosted runs. The shared selector strengthens select-control boundaries and text; relay routing, endpoint values and model selections retain their existing behavior.

### Unified Studio settings (2026-10-07)

The launcher and Servers page share `ModelSettingsForm`. Save settings saves
sampling through its existing API, then applies changed or unloaded Studio
settings through the load API and waits for verification. Run uses that same
sequence before submitting. Failures retain entered values and prevent submission;
a sampling-only change verifies live settings without reloading a resident model.
The load actions already refetch endpoint metadata; completion does not require a
second server probe or gateway registration. Worker automatic loads
prefer saved load options over observed defaults; frozen-route admission still
refuses a context, quantization or sampling change. Other server kinds retain
their sampling-only form.

API loads reserve the endpoint under the worker admission transaction lock before
waiting for running trials. The durable reservation prevents new admissions and
expires after the wait and load budgets if the API process dies. Progress after a
restart reports a settings mismatch as a failed load with requested/actual values.
After active trials drain, the load checks for a routing edit or revocation before
resolving credentials and dispatching to Studio.
Tracked completed loads also verify current settings; a variant rename is followed
through the initiating job's stable model identity. Load progress verifies only a
saved request: a model nobody saved settings for reads loaded even after a reload from
Studio's own UI changed its context or lanes, since stored facts are an observation. Saved JSON argument arrays are
validated and restored as tuples before adapter replay. The four freeform load
settings allow at most 200 characters each, and the persisted request allows at
most 32 KiB of serialized JSON. NUL in any setting or argument is a validation error,
since Postgres cannot store it. Load verification checks model, context, lanes and
variant only; the optional settings (KV cache type, speculative decoding, GPU memory
mode, extra arguments) are not compared, and the run records the values Studio reports.
Saved requests have no count cap, and revoking a server keeps them. Failed loads keep
saved intent.

Harbor Analyze preserves a retained legacy `sh-...` model alias through an explicit plan opt-in after readmission, and uses self-hosted smoke proof when rebuilding its transport. Ordinary plan construction keeps its canonical-name requirement. The existing endpoint ownership and frozen-route admission checks run before the new analysis route on every lane.

A changed analyzer harness uses its own proven gateway protocol on the new route, leaving the source route intact.
Self-hosted admission rechecks the unchanged frozen snapshot against that protocol; incompatible carried sampling remains an inline refusal on every lane.

## Refresh decision unit tests

`test_endpoint_refresh_decisions.py` exercises model fact merging, certificate and build state, changed-row registration, alias retention and retirement, disappeared models, and gateway refusal handling using typed synthetic probe results. It records the endpoint lock request, probe arguments, writes, registrations and detach calls in order. The mocked tests do not establish PostgreSQL lock acquisition or gateway behavior and never connect to a real endpoint, gateway, database or secret store.

`test_endpoint_catalog_decisions.py` covers the remaining endpoint list, cleanup sweep, alias, lock and catalog decisions. It uses modeled row filters, exact joined statement inputs, synthetic resolver results and gateway responses; it records lock/refresh/delete ordering and does not establish real PostgreSQL locking or network or gateway behavior.
