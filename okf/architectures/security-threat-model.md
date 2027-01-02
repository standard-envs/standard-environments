---
type: architecture
title: "Standard Environments Threat Model"
description: "Living threat model for the multi-user benchmark, agent execution, credential routing, evidence, and cloud-control surfaces of Standard Environments."
tags:
  - security
  - threat-model
  - stride
  - multi-tenant
  - agentic-ai
  - supply-chain
status: draft
sources:
  - id: implementation-trace-studio-local-spike
    resource: "scripts/trace_studio_spike/relay.py"
  - id: implementation-trace-studio-local-launcher
    resource: "scripts/trace_studio_spike/launcher.py"
  - id: implementation-identity
    resource: "packages/ge-core/src/ge_core/ports/identity.py"
  - id: implementation-secrets
    resource: "packages/ge-core/src/ge_core/adapters/local_secrets.py"
  - id: implementation-evidence
    resource: "packages/ge-core/src/ge_core/harbor/evidence.py"
  - id: implementation-storage
    resource: "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
  - id: implementation-gateway
    resource: "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - id: implementation-agents-router
    resource: "services/api/src/ge_api/routers/agents.py"
  - id: implementation-live-relay
    resource: "packages/ge-core/src/ge_core/live_relay.py"
  - id: implementation-live-trajectory
    resource: "packages/ge-core/src/ge_core/live_trajectory.py"
  - id: implementation-job-logs
    resource: "services/api/src/ge_api/services/job_logs.py"
  - id: implementation-runner-contract
    resource: "packages/ge-core/src/ge_core/runner_contract.py"
  - id: implementation-role-credentials
    resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - id: implementation-gcp-container-boundary
    resource: "packages/ge-core/src/ge_core/gcp_batch/client.py"
  - id: implementation-compose-host-control
    resource: "packages/ge-core/src/ge_core/harbor/compose_networks.py"
  - id: implementation-settings
    resource: "packages/ge-core/src/ge_core/config.py"
  - id: implementation-cloud-sql
    resource: "infra/control-plane/modules/cloud-sql/main.tf"
  - id: implementation-bundle-indexer
    resource: "services/api/src/ge_api/services/bundles.py"
  - id: implementation-task-listing
    resource: "services/api/src/ge_api/routers/tasks.py"
  - id: implementation-forks
    resource: "services/api/src/ge_api/services/forks.py"
  - resource: "services/api/src/ge_api/services/temporal_control.py"
  - id: implementation-worker-construction
    resource: "services/worker/src/ge_worker/main.py"
  - id: implementation-repo-import-activities
    resource: "services/worker/src/ge_worker/repo_imports.py"
  - id: implementation-repo-import-workflow
    resource: "services/worker/src/ge_worker/workflows/repo_import.py"
  - id: implementation-repo-import-service
    resource: "services/api/src/ge_api/services/repo_imports.py"
  - id: implementation-dataset-publication
    resource: "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - id: implementation-dataset-worker
    resource: "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
  - id: implementation-admin-cli
    resource: "services/api/src/ge_api/cli.py"
  - id: implementation-worker-dependencies
    resource: "services/worker/pyproject.toml"
  - id: implementation-task-orgs
    resource: "services/api/src/ge_api/services/orgs.py"
  - id: implementation-identity-lifecycle
    resource: "okf/runbooks/workos-identity-lifecycle.md"
  - id: implementation-run-purge
    resource: "services/api/src/ge_api/routers/run_purge.py"
  - id: implementation-run-purge-service
    resource: "services/api/src/ge_api/services/run_purge.py"
  - id: implementation-principal-repository
    resource: "services/api/src/ge_api/services/identity.py"
  - id: implementation-api-keys
    resource: "services/api/src/ge_api/services/api_keys.py"
  - id: implementation-web-headers
    resource: "web/next.config.ts"
  - id: implementation-web-proxy
    resource: "web/src/proxy.ts"
  - id: implementation-human-review-csp
    resource: "services/api/src/ge_api/routers/human_reviews.py"
  - id: owasp-threat-modeling
    resource: "https://cheatsheetseries.owasp.org/cheatsheets/Threat_Modeling_Cheat_Sheet.html"
  - id: nist-data-centric-threat-modeling
    resource: "https://csrc.nist.gov/pubs/sp/800/154/ipd"
  - id: nist-generative-ai-profile
    resource: "https://doi.org/10.6028/NIST.AI.600-1"
  - id: mitre-atlas
    resource: "https://atlas.mitre.org/"
  - id: slsa-1-2
    resource: "https://slsa.dev/spec/v1.2/"
  - id: lifeos-threat-model
    resource: "https://github.com/danielmiessler/LifeOS/blob/main/LifeOS/install/skills/ThreatModel/SKILL.md"
generated:
  by: "claude/retire-ec2-lane"
  at: "2026-10-05T17:41:55Z"
verified:
  - by: "claude/import-archives"
    at: "2026-10-12T13:42:13Z"
    details: "Import archives (2026-10-12): the credential-check row says a repository import does not count a nested archive as a finding."
    method: "Read the changed sentence against repo_imports.import_task and upload_secrets._reasons/check_upload_secrets; test_a_folder_holding_a_code_snapshot_imports red then green. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T12:25:09Z"
    details: "Upload sessions (2026-10-11): the credential-check row adds upload session finalize."
    method: "Read the row against services/upload_sessions.finalize, which feeds every file's bytes to member_scan and then calls check_upload_secrets with the session's allow globs. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T08:30:00Z"
    details: "In-app plugin runs (2026-10-12): adds TM-30 (an egress-enabled agent holds the admin's credential while reading launcher-written run files) and its risk acceptance record, accepted by the principal until metering and a credential proxy exist."
    method: "Read each implemented control TM-30 names against plugin_runs.save_settings, plugin_exec.sandboxed and credential_material, credentials.revoke_credential and ge_worker.plugin_runs.poll; their tests are in test_plugin_exec.py, test_plugin_runs_api.py and test_plugin_run_activities.py. The rest of the note was not re-read."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:50:47Z"
    details: "Threat register: the phase-scoped credentials row says a task graded in place runs its verifier, with the judge role, on the agent VM."
    method: "Read the row against GcpBatchRunner.submit (one agent manifest, verifier on) and gcp_batch/runner._build_spec, which drops only the agent credential and only for the grader phase; the rest of the note was not re-read."
  - by: "claude/import-fanout"
    at: "2026-10-12T00:32:11Z"
    details: "Threat register: TM-29 now says an import holds up to 8 import slots and connections, so the 100 slots serve about 12 imports at once."
    method: "Read the TM-29 row against RepoImportWorkflow's FOLDERS_IN_FLIGHT bound and ge_worker/main.py's imports worker (max_concurrent_imports) and database_settings overflow; the rest of the note was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T15:16:15Z"
    details: "Merge of main (#814): the credential-check row names analyses of every target."
    method: "Read the row against services/analyses.store_analysis after the merge. The rest of the note was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T07:11:58Z"
    details: "Credential check (2026-10-11, round 16): the control row lists every checked write path and what is left out. The rest of the note was not re-read."
    method: "Read the row against upload_secrets, routers/bundles.py, services/skill_overlays.py, repo_imports.import_task, round_analyses.store_round_analysis, authoring.write_draft_file/compile_draft and private_versions.save_private_version."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:01:20Z"
    details: "Credential check (2026-10-11): added the control row for the server-side credential check on bundles, skill overlays, repository imports and round analyses. The rest of the note was not re-read."
    method: "Read the new row against upload_secrets.check_upload_secrets, routers/bundles.py, services/skill_overlays.py, repo_imports.import_task and round_analyses.store_round_analysis; test_a_folder_holding_a_credential_is_refused and test_a_round_analysis_holding_a_credential_is_refused fail on the prior source."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T00:43:23Z"
    details: "Run readiness: TM-28 cites the supersede block by name (bundles.index_prepared_bundle), not by a line that moves. A push now also repoints benchmarks, only when the superseded version is the pusher's own and only the pusher's live benchmarks, so a takeover moves no one else's benchmark."
    method: "Read the TM-28 row against index_prepared_bundle's supersede block and repoint_members (owner_id and archived filters) at this branch's head. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:10Z"
    details: "Threat register: TM-28 moves from Partial to Implemented, the org guard in services/orgs.py, with its residual accepted."
    method: "Read org_refusal and its callers in bundles.py, authoring.py, review.py and forks.py against test_task_orgs.py, which covers each refusal and exemption; the rest of the note was not re-read."
    status: pass
  - by: "claude/security-gaps"
    at: "2026-10-10T23:33:14Z"
    details: "Threat register: adds TM-28 (task-name takeover through push and import) and TM-29 (imports sharing the control worker's activity slots)."
    method: "Read index_prepared_bundle's version allocation and supersede, the task list's superseded filter, the fork occupied-name guard, PostgresDatasetPublisher's indexing (constructed only by the admin-checked CLI and the admin-checked dataset worker), the control worker's construction in ge_worker/main.py, RepoImportWorkflow's sequential folder loop and 15-minute folder timeout, and the folder activity's transaction around import_task, which spans its GitHub reads; the rest of the note was not re-read."
    status: pass
  - by: "codex/skill2env-docs-consolidation"
    at: "2026-10-10T13:50:46.220869+00:00"
    method: "Conflict repair: preserved main body and verification records at eda2f56c2; changed only incoming Skill2Env links to the consolidated specification. Checked the unchanged main body after link normalization. Other passages were not re-verified."
    status: pass
  - by: "claude/self-service-api-keys"
    at: "2026-10-08T20:30:00Z"
    method: "Self-service keys (2026-10-08): read the TM-01 row against deps.require_session, routers/settings.py and services/api_keys.py; test_api_keys_self_service.py covers each rule. The rest of the note was not re-read. Earlier: API-key bridge (2026-10-08): read the TM-01 row against web/src/app/api/ge/[...path]/route.ts and api-transport.ts (presentedApiKey, forwardApiKeyRequest); route.test.ts and api-transport.test.ts cover key forwarding, non-key bearers, session precedence and the dev bridge. The rest of the note was not re-read. Earlier: On-demand agent hosts (2026-10-08): read the sentence against harness_hosts.py and local_runner._render_config. The rest of the note was not re-read. Earlier: Email from the token (2026-10-08): Attestation only: read the Principal row of the controls table against ports/identity.py; Principal, roles and capabilities are unchanged. The rest of the note was not re-read. Earlier: Compaction switch (2026-10-07): read the 'Phase-scoped credentials on the batch lane' row against LocalHarborRunner._credential_channels and RoleCredentialChannel: the per-agent values added are non-secret compaction settings and each role still receives only its own key; the rest of the body was not re-read. Earlier: Self-hosted names (2026-10-06): read only the TM-10 row against model_shapes.py (SELF_HOSTED_MODEL_PATTERN) and test_a_run_names_a_self_hosted_model_by_its_own_id; the rest of the note was not re-read. Earlier: Docker-lane verifier files (2026-10-06): read only the evidence row against evidence._rotated_before_grading, results._reads_verifier_files and test_r4a_agent_preseeded_evidence_is_not_authoritative, whose assertions are unchanged. TM-06 and the rest of the body were not re-read. Earlier: Counted evidence (2026-10-06): read only the evidence row of the control inventory against evidence.UNPROVEN_EVIDENCE_REASONS, trial_policy.counted_evidence, the absence of any production writer of run-binding.json, reference-envelope.json and end-observation.json (grep outside tests), and the gcpbatch-only prod value in deployment_switches.py. TM-06 and the rest of the body were not re-read. Earlier: Aikido YAML finding (2026-10-05): read only the added TM-27 loader clause against _ComposeLoader; three Python constructor probes are rejected on baseline and current source, and 323 scoped Compose checks pass. No live isolation or whole-note verification is attested. Earlier: EC2 lane retired (2026-10-05): read against ge_core/lanes.py, harbor_plugin_shim.py (no ec2_session_state; _is_supported accepts docker only) and harbor/evidence.py (_SUPPORTED_ENVIRONMENT_TYPE is docker). Earlier: Checkout identity (2026-10-05): rewrote the runner-toolchain-contract row against runner_contract.repo_root, source_commit and CheckoutSourceUnavailable. Earlier: Identity boundary (2026-10-04): read the changed account-separation passages against RunnerCloudBuildSettings. The equality regression fails on prior source; all 26 focused Cloud Build checks pass after the fix, including distinct and unset-controller compatibility. Explicit controller/build equality refuses settings validation. This is source validation only, not a new live rollout, build, trial or whole-note verification. Earlier: Cache warning (2026-10-04): a fresh real-shell regression failed when cleanup returned 1 after healthy activation; nine installer checks pass locally, two Linux activation checks skipped; all eleven pass on Linux after the regression failed there. Failed cache pruning reports a warning while preserving activation success; failed readiness still fails and skips pruning. This tests the installer only; the running signer code is unchanged. Earlier: Existing-host feedback (2026-10-04): read only changed signer installation, trust-version and Temporal metadata-isolation passages against the attended provisioner, fetch_trust, units and nft policy. 244 focused checks passed locally; three Linux-only checks were skipped there. On Linux, seven metadata-isolation regressions failed on prior source and all eight checks passed after the fix, including real IPv4/IPv6 HTTP and DNS-over-TCP probes in a fresh network namespace. All nine attended installer checks passed on Linux; three prior-source installer regressions and separate interpreter/prune regressions failed before fixes. Automatic application updating was removed; image builds still fetch reviewed main on demand. Root, proxy and signer remain trusted metadata principals. This entry does not attest final runtime rollout, a new build/trial, reboot or whole-note verification. Earlier: Rejection-write failure (2026-10-04): the Linux /dev/full regression failed on b1e3c2fdb and passes after restoring the old link before a guarded marker write; all nine release/provision checks pass. Existing-host update b1e3c2fdb activated as 37512@ge-dev-temporal; Type=notify waited 41 seconds for Temporal startup, service restarts remain zero, and matching signer trust, metadata credential renewal, Cloud Build list access, private registry inspection and both fresh poller types passed again. No build, trial or whole-note verification is attested. Earlier: Review fixes (2026-10-04): read only signer update, readiness and trust-rotation passages against the current scripts, Type=notify unit and runner_main. 218 focused tests passed locally; four Linux release tests were skipped there. On existing Linux, three new regressions failed on prior scripts and all eight release/provision checks passed with fixed scripts. Actual rename-then-interruption trust regression failed before its fix; six trust checks pass. Unix readiness datagram and worker-context ordering checks pass. Reviewed-main installer authority is documented as a remaining TM-17/TM-24 risk, not sandboxing or formal risk acceptance. These checks launch no build or trial and do not attest new runtime activation or whole-note verification. Earlier: Production signer activation (2026-10-04): deployed 0dab736ba on existing ge-dev-temporal with no new cloud resources. Real VM metadata credentials refreshed controller impersonation, fetched matching signer trust, listed Cloud Build and inspected the private runner registry. Both runner workflow/activity pollers identify 35777@ge-dev-temporal; no Mac poller remains. The main API is healthy and its worker has zero restarts. This attests those checks only, not the full threat model or a new production trial. Earlier: Existing-host signer (2026-10-04): read only the changed runner-controller and trust-distribution passages against controller_credentials, fetch_trust and existing-host systemd/provision/release assets. 210 focused controller, executor, admission, registry, trust-fetch and role checks passed. Host IAM and production startup are not attested by this entry. Earlier: Daily limits follow-up (2026-10-04): Read only the runner build admission and runtime allowance paragraph against RunnerCloudBuildSettings and claim_build_budget; daily ceilings are unset by default, while the global active slot and per-build timeout remain. The focused publisher checks passed 188 tests. No new live build or trial, and no whole-note re-verification. Earlier: Read the TB7/TB12 rows, the live-relay control row and TM-07 against job_logs.phase_storage: the estate refusal still runs before either store is built, and both buckets are this deployment's. Earlier: Read the managed uv paragraph against build_config and the shared recipe formula; both generated-command regressions execute real uv against a conflicting source .python-version, and both policy changes alter the recipe epoch. Scope is this paragraph. Earlier: Managed submission review (2026-10-03): read definite-create rejection fencing, lost-ack exact terminal recovery, retryable global contention and controller/build-SA authority separation against runner_cloud_build, runner_build_executor, runner_build_budget and the provisioning runbook. The new regressions failed before the fixes; 311 focused tests passed afterward, scoped Ruff and mypy passed. Read tracked project-environment refusal and the shared managed-environment recipe input against runner_contract and build_config; real Git-bundle regressions cover directories and symlinks, and an untracked controller environment keeps its epoch. Pinned uv 0.11.32 with Python 3.13.12 executed a benign sitecustomize marker from a bundled environment while the probe exited zero; the same probe with a fresh out-of-source environment exited zero without the marker. Default mypy reproduces a pre-existing google.cloud.storage namespace error on baseline. Live managed build 62af936c-c001-4e59-9dfc-14ce46aa031b succeeded with the frozen no-index probe and installed 117 packages; this is counterproof to the runtime-wheel absence claim, not deployed IAM attestation. Earlier: Docker-lane image pins (2026-10-03): added one supply-chain bullet; read against pinned_environment.effective_services, pin_overlay and PinnedDockerEnvironment._run_docker_compose_command, local_runner._render_config (pinned import and kwargs set only for a docker job with frozen images) and local_image_staging._present (exact repository@digest). Earlier: Pre-submission slot review (2026-10-03): Read generation-fenced preparation-failed markers, active-slot release and unchanged-marker recovery against runner_build_executor and runner_build_budget; executor/admission regressions passed 73 tests. Rolling charges remain; uncertain create acknowledgements stay occupied. Earlier: Publisher follow-up (2026-10-03): Read controller configuration validation and recipe guards; root uv.toml and import-root Python startup modules refuse before managed execution. Explicit-port Artifact Registry bases retain their full auth authority. Read both key distributions in the signer runbook against startup preflights. Recipe/executor suites passed 66 tests; no cloud deployment or toolchain build performed. Earlier: Managed builder review: Read managed wheelhouse, exact backend hashes, multi-host bootstrap authentication and allowance validation against their implementations; 145 builder regressions passed, plus executable pinned-uv offline proof. Scope is these runner sections; deployment remains unverified. Earlier: Runner staged export review: Read shared frozen export arguments against actual locked output: neither staged Harbor VCS dependency nor editable workspace paths enter hashed runtime installation; 29 runner-code tests passed. Early recipe formulas retain compatibility until their coordinated activation layer. Earlier: Runner publication review: Read trusted image export, logical requirement/hash contract and Docker binary-only hash enforcement against runner_code and the build recipe. Offline pip regressions reject tampered same-version wheels, missing hashes and sdists; the locked wheel installs. Signer admission template configures a separate evaluator public key and verifies a real signature. Managed cloud/IAM deployment remains separate. Earlier: Local Docker public digests (2026-10-02): added one supply-chain bullet; read against local_image_staging._verify_pulled (exact repository@digest and linux/amd64 after pull, fail closed) and the unchanged central path. Earlier: GPU host setup key pin (Codex security review, PR 641): the section now says the signing key file is checked against a pinned SHA-256 before apt trusts it; read against client.TOOLKIT_KEY_CHECK and GPU_HOST_SETUP; test_the_toolkit_key_is_pinned_before_apt_trusts_it red then green. Earlier: Bridge-safe task Compose (PR 659, 2026-10-03): the phase-scoped credentials row and TM-27 read against compose_networks.py and bundles.parse_bundle; the row keeps main's passwd-home sentence (PR 664). Re-read after merging the PR 662 sweep. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: OKF sweep (2026-10-02): read the TM-06, TM-17, scope, diagram, live-relay and hosted-VM passages against packages/ge-core/src/ge_core/runner_contract.py (image_contract_digest, contract_mismatch_reason), adapters/ec2_lane.py, config.py secrets backends, infra/main-vm/env.example and okf/architectures/aws-batch.md and aws-ec2-lane.md. Review fix (2026-10-03, round 4): read it against infra/main-vm/env.example; the deployed secret was not read. Earlier: Read against LocalHarborRunner._child_env (allowlist, no HOME, _has_home via pwd) and images/control-plane/Dockerfile; SSH known_hosts stays per job via the EC2 environment's UserKnownHostsFile. Earlier: Read against LocalHarborRunner._child_env (allowlist plus runner-owned HOME); test_harbor_gets_a_per_job_home_when_the_worker_has_none red then green. Earlier: Stored CLI lists, cleanup (2026-10-02): the vendor-CLI control row now cites cli_listing.list_with_cli and the baked, digest-checked binaries instead of the removed _CachedCliCatalog; read against baked_clis.py, build_hosted_image.py _stage_clis, the control-plane Dockerfile CLI layer, pinned_clis.py (member rule), adapters/model_catalogs.py, capabilities.py and mise.toml; baked rows resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image."
    details: "Self-service keys (2026-10-08): TM-01's mitigation names the Settings key routes, their session-only rule, cap, rate and audit. Earlier: API-key bridge (2026-10-08): TM-01's mitigation names the bridge forwarding a presented ge-sk bearer with no session, without the origin check. Earlier: On-demand agent hosts (2026-10-08): the Skill2Env controls paragraph states which hosts an agent reaches on an on-demand task. Earlier: Email from the token (2026-10-08): Attestation only: no note text changes; ports/identity.py adds a keyword-only email argument to PrincipalRepository.resolve. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Self-hosted names (2026-10-06): TM-10 existing controls now name the fixed self-hosted namespace. Earlier: Docker-lane verifier files (2026-10-06): the evidence row says when the unproven stamp's verifier files are read. Earlier: Counted evidence (2026-10-06): the evidence row now says the Docker lane cannot earn host_attested and that an unproven-isolation stamp no longer hides a graded run. Earlier: EC2 lane retired (2026-10-05): the scope list, the data-flow diagram and TM-06's treatment drop the EC2 lane and its session probe. Earlier: CAS as sole source (2026-10-03): job_logs.phase_storage changes only which of two same-estate buckets serves a pre-U9 tree; the estate check, masking and TB12 live-relay rows are unchanged, so no row moves."
    status: pass
stale_after: "2026-12-18T00:00:00-05:00"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/runbooks/agent-and-review.md"
covers:
  - "scripts/trace_studio_spike/*"
depends_on: []
implements: []
supersedes: []
---

# Standard Environments Threat Model

## Review contract

This file is the canonical threat-model source for repository reviews. Configure
the review system with this repository-relative path:

```text
okf/architectures/security-threat-model.md
```

Do not regenerate the model on every review. A change must update this file in
the same pull request when it adds or materially changes an asset, entry point,
trust boundary, privileged operation, credential path, execution environment,
external dependency, or security control. Review findings should cite an
existing threat ID or propose a new one.

This is a living design and risk artifact, not a claim that every listed
mitigation exists. The threat register distinguishes:

- **Implemented**: confirmed in the current repository source.
- **Documented**: described by an accepted architecture or ADR but not fully
  re-proven during this review.
- **Required**: a security requirement or open treatment, not a current control.
- **Accepted**: a named temporary risk that must retain an owner and review date.

## Method and source decision

The model uses OWASP's four-question process to define scope, enumerate what can
go wrong, select treatments, and make validation explicit. STRIDE supplies the
general threat prompts. NIST SP 800-154 supplies the data-centric view and
qualitative likelihood/impact framing. MITRE ATLAS, the OWASP Top 10 for LLM and
Generative AI, and NIST AI 600-1 add AI-specific abuse cases. SLSA 1.2 and NIST
SSDF cover source, dependency, build, and artifact integrity.

LifeOS is an influence, not the source of truth. Its public project site
describes deterministic security gates as a product goal, while its security
policy and ThreatModel skill provide the actionable detail used here. This
model adopts its useful
practices—map the actual path to sensitive data, treat unclassified data as
sensitive, analyze blast radius through reachable assets, keep secrets out of
the risk artifact, and give risks owners and review dates. It does not inherit
LifeOS's single-principal/local-machine assumptions or its public-mirror release
boundary. Standard Environments has different high-value boundaries: multiple
users, hostile task content, autonomous agents with tools, cloud batch workers,
provider credentials, judge isolation, and score/evidence integrity.

### Assessment baseline

- Repository revision inspected: `f905058f` on `main`, including the earlier
  merged judge/harness catalog changes in its history.
- Assessment date: September 3, 2026.
- Evidence basis: repository source and OKF documents plus the primary public
  references listed below. No deployed cloud IAM, bucket policy, network
  policy, database grants, or production identity-provider configuration was
  inspected. Controls that depend on those are Documented or Required, not
  Implemented.
- NIST SP 800-154 remains an initial public draft. It is used only for its
  data-centric modeling principles, not presented as a final compliance
  standard.
- 90-day review: revision `a418de7f` on `main`, September 19, 2026. Every merge
  since the baseline was walked against the review triggers below. New since
  the baseline and folded in: the AWS Batch execution lane (PR 248, since retired 2026-10-02), durable
  API keys and the dev header's removal from the API contract (402, 403), the
  runner-image contract digest and Harbor pin (233c, 426), CheaperInference
  routing and the LiteLLM management/runtime split (338, 348, 357), the live
  relay and console (414), results living in the bucket and database with
  every failed run retryable (445), the per-user credential cap (424, since removed 2026-11-09) and the
  subscription concurrency cap (429). Evidence basis unchanged: source and OKF
  documents; no deployed cloud configuration inspected.

## Scope

### In scope

- The web client, FastAPI API, local and Cloud SQL PostgreSQL metadata, local and GCS
  content-addressed storage, workers, Temporal orchestration, Harbor harnesses,
  local Docker execution, GCP Batch execution (AWS Batch retired 2026-10-02, the AWS EC2 lane 2026-10-05), agent and grader
  images, the per-job named object store the batch VMs publish live state to,
  provider/model gateways, self-hosted model relay, credential storage and
  transport, run, trial and job-log streams,
  retained artifacts, scoring, and review/build supply chain.
- Local development and intended hosted multi-user operation. Controls that
  are safe only on loopback are marked as such.
- Confidentiality, integrity, availability, tenant isolation, evaluation
  validity, provenance, cost containment, and operator observability.

### Out of scope

- Vulnerabilities inside a third-party model provider's internal systems after
  a request has crossed the provider boundary, except provider selection,
  disclosure, retention, and billing risks that GE can control.
- Physical compromise of developer or cloud hardware and compromise of the
  underlying Google Cloud control plane. Stolen developer/cloud credentials and
  malicious dependencies remain in scope.
- Whether benchmark content is pedagogically valuable. Malicious, poisoned, or
  integrity-breaking benchmark content is in scope.

## Security objectives

1. A caller can read, mutate, run, cancel, or administer only resources allowed
   by the server-resolved principal and capability set.
2. One tenant's API keys, OAuth material, endpoints, tasks, private apps, logs,
   artifacts, and costs never cross into another tenant's execution or view.
3. An agent can receive only the credentials and task material required for its
   phase; it cannot access judge secrets, hidden rubrics, gold answers, or the
   grader runtime.
4. A score is published only when the recorded agent output, verifier result,
   identity, digest, and execution lineage agree. Infrastructure failure is
   never presented as agent success or a meaningful zero score.
5. Task, image, dependency, and evidence bytes are bound to immutable identities
   and verified at every authority transition.
6. User-controlled URLs, models, prompts, task files, logs, and artifacts remain
   data. They cannot silently become trusted instructions, filesystem paths,
   network destinations, HTML, shell commands, or control-plane input.
7. Fan-out, retries, model use, cloud resources, and retained data are bounded,
   attributable, cancellable, and observable.

## Assets and classification

Unclassified data defaults to **Restricted** until a path or schema assigns a
lower class. Classification describes impact, not database access policy.

| Class | Assets | Required property |
|---|---|---|
| Restricted | API keys, OAuth and refresh tokens, gateway master keys, cloud credentials, relay connector tokens, runner-publication builder private keys, signing/HMAC keys, and any such values missed by telemetry redaction | Never committed or logged; never returned after creation; one-time delivery of an enrollment secret is permitted only to its authorized owner over the protected creation response; never exposed across tenants/phases; encrypted or held in a private local store; revocable |
| Confidential | Private benchmark/task content, hidden tests, gold answers, user endpoints, trajectories, agent files, prompts, model responses, billing and usage records, and captured HTTP URLs, headers, bodies, user identifiers, and request metadata | Owner-scoped access, except what ADR-0014 opens to a shared organization's members; minimized provider disclosure; retention and deletion controls |
| Integrity-critical | Scores, reward details, run/trial state, manifests, digests, image references, provenance, attestations, audit events | Authenticated origin, immutable identity, replay resistance, internally consistent lineage |
| Availability-critical | API, queue/Temporal state, workers, CAS, database, relay, provider routes, GCP quotas/reservations | Bounded work, recovery, truthful status, cancellation, no orphaned spend |
| Public | Explicitly published benchmark metadata, public documentation, approved images/packages | Release gates; no Restricted or Confidential residue |

A shared organization's members read its private tasks, benchmarks and runs; [ADR-0014](../adrs/adr-0014-private-means-organization.md) lists what stays closed to them.

A campaign is the exception for its own runs: a campaign job's trajectory, live stream included, is readable by every signed-in user while its board is (`campaign_job` in `services/visibility.py`), because its tasks are public and the join form says so before a launch. Run logs stay owner-scoped, and live frames are scrubbed of credentials on every lane.

## Actors and attacker capabilities

| Actor | Legitimate capability | Threat capability considered |
|---|---|---|
| Anonymous network client | Public or health routes only | Route discovery, malformed requests, credential stuffing, resource exhaustion |
| Contributor | Author and run allowed tasks; manage own credentials/endpoints | IDOR, cross-tenant access, quota abuse, malicious tasks, prompt injection, artifact poisoning |
| Lab user/reviewer | Read and evaluate permitted material | Premature access to hidden evidence, score manipulation, data exfiltration |
| Administrator/operator | Catalog, infrastructure, and security operations | Accidental broad exposure, privilege misuse, unsafe emergency bypass |
| Autonomous agent/harness | Model calls and task tools inside a sandbox | Arbitrary code, network probing, secret discovery, persistence, grader/evidence tampering |
| Benchmark/converter author | Supplies repositories, datasets, images, tests, and apps | Poisoned source, path traversal, malicious build steps, hidden exfiltration |
| Model/provider/relay peer | Receives prompts and returns untrusted output | Data retention, malicious output, model substitution, usage inflation, route confusion |
| Dependency/image publisher | Supplies packages, actions, images, CLIs | Typosquatting, maintainer compromise, malicious release, provenance forgery |
| Compromised worker/service | Holds one service identity and current workload | Lateral movement, tenant/phase credential theft, fabricated status or evidence |

## System model and trust boundaries

```mermaid
flowchart LR
  U[User or CLI]
  WEB[Web client]
  API[FastAPI API]
  DB[(Local or Cloud SQL PostgreSQL metadata)]
  SEC[(Secret store)]
  CAS[(Local or GCS CAS)]
  T[Temporal or job queue]
  W[Worker and control plane]
  A[Agent sandbox or GCP Batch VM]
  G[Grader sandbox or GCP Batch VM]
  OBJ[(Per-job phase prefix in GCS)]
  M[Model provider or LiteLLM/OpenRouter]
  R[Platform relay]
  SH[User self-hosted model]
  REG[Source, package, action, and OCI registries]

  U -->|TB1 browser/API input| WEB
  U -->|TB1 bearer or dev identity| API
  WEB -->|TB1 authenticated API| API
  API -->|TB2 owner-scoped metadata| DB
  API -->|TB3 opaque secret refs| SEC
  API -->|TB4 digests and objects| CAS
  API -->|TB5 durable commands| T
  T -->|TB5 leased work| W
  W -->|TB6 agent-scoped task and credential| A
  A -->|TB7 untrusted artifacts| CAS
  CAS -->|TB7 verified handoff| G
  A -->|TB12 scrubbed live batches| OBJ
  OBJ -->|TB12 bounded reads per request| API
  API -->|TB1 bounded trial and job-log streams| WEB
  SEC -->|TB6 judge-only credential| G
  A -->|TB8 model request| M
  G -->|TB8 judge request| M
  M -->|untrusted response| A
  M -->|untrusted response| G
  M -->|TB9 upstream route| R
  R -->|TB9 probe-pinned or authenticated relay route| SH
  REG -->|TB10 reviewed and pinned inputs| W
  REG -->|TB10 reviewed and pinned inputs| A
  REG -->|TB10 reviewed and pinned inputs| G
```

| Boundary | Crossing | Required checks |
|---|---|---|
| TB1 Client to API | Identity, user input, browser rendering | Real authentication outside local-only mode; server-side authorization; schema/size limits; CSRF/XSS protections appropriate to auth mode |
| TB2 API to metadata | Tenant-owned rows and state transitions | Owner/capability predicate on every operation; transaction and concurrency invariants; connector-only IAM access; separate runtime/migrator roles; audit attribution |
| TB3 API/worker to secrets | Secret material by opaque reference | Owner and role binding; least privilege; KMS envelope encryption (hosted) or private filesystem (local); no value in DB/log/ref; revocation and refresh concurrency |
| TB4 Services to CAS | Task, dataset, run, and evidence bytes | Digest and size verification; non-symlink safe paths; immutable writes; type and decompression limits |
| TB5 API to asynchronous control plane | Durable commands, retries, cancellation | Authenticated submitter identity; idempotency; bounded retries/fan-out; truthful terminal state |
| TB6 Control plane to execution phase | Workload, image, credentials, configuration | Digest-pinned image; per-job identity; agent/judge secret separation; expiry; cleanup. The refinement service's jobs share one account (`ge-refinement-job`) instead, so it is granted no bucket, secret or database user; the service alone holds those, and opens the data of the owner that the app's signed claim names (ADR-0086). A job's VM proves which job it runs with its Google-signed identity token, which the service checks against Batch, and gets a login on its owner's rows, a storage token for its run's folder, which lasts an hour at most, and a key for the app. The service closes the login, and ends its sessions, when it hears that the job ended. If it never hears of it, the login can sign in for as long as the job could have run. A hijacked job can still read and change all of its owner's rows, in all of that owner's workflows, and hold up another person's work with a database lock, as long as it can sign in or has a session. Nothing limits what one job's login uses of the database server either, which the app's own database shares: it can use up the connections, or fill the table of locks, and then nobody can sign in to any database there ([README](../../infra/refinement/README.md)). |
| TB7 Agent to grader | Files produced by hostile code | Explicit allowlist; size/count/type limits; scrub; digest; fresh grader; no executable trust inheritance |
| TB8 Runtime to model provider | Prompts, tools, credentials, responses, usage | Explicit route and credential binding; data-egress policy; timeout/budget; response treated as untrusted |
| TB9 Platform gateway/relay to user endpoint | User-selected network destination and model catalog | HTTPS or authenticated relay; probe-time DNS/IP validation and pinning; no probe redirects/private targets; serving-path egress enforcement required; scoped tokens; route ownership |
| TB10 Supply chain to runtime | Source, dependencies, actions, images, harnesses | Review, exact pins, age policy, digest/provenance verification, vulnerability response |
| TB13 Runner builder to runtime | External verification key and signed publication identity | The builder private key is Restricted; runtimes receive only its public key. A valid signature authenticates that authority, not an uncompromised builder. Separate builder identity, host and activity queue; restrict key and registry access; rotate trust after compromise. Deployment enforcement lands with the publisher and adoption layers. |
| TB12 Agent VM live publication to the API | Step batches, meta, a trial index and a log tail the agent VM writes under its job's phase prefix while the phase runs; since 445 the API reads them straight from the bucket on each trial-stream poll and job-log read, and nothing is mirrored to disk | The VM scrubs with its own secret payload before writing; the API treats every object as hostile: bounded reads per object (a batch up to the 64 MiB live stream budget, 64 KiB meta and index, 256 KiB tail), at most 64 batches per trial per read, which stops after the batch that crosses 32 MiB (so at most 32 MiB plus one batch, up to 64 MiB), a 4,096-name discovery listing when the index is missing, a read that stops at the first unreadable batch and is streamed as degraded, a step-1 batch or a boundary object (`restart: true`, ticket 450) that starts the read over so one read never splices two executions, the prefix deleted with the job's scratch. Not present: a cap on concurrent relay-backed streams per viewer or per job, or a rate on bucket reads per job (Required, TM-25) |
| TB14 Cloud events to the worker | Job and execution names in Batch state-change messages (`ge-batch-events`) and Cloud Run audit entries (`ge-run-events`) | Only the Batch service agent and the log sink's writer identity publish; the worker pulls as `ge-batch-worker`, subscriber on its own deployment's subscriptions only. Batch and plugin events mark matching active rows for a provider read. For the configured Search v2 job, the worker checks the full parent and execution ID before notifying the [waiter](../runbooks/worker-loop.md#search-v2-builds) for that exact name. The provider supplies the state in both cases. The worker acknowledges unmatched names and scrubs logged text. The refinement service's topic (`ge-refinement-job-events`) follows the same rule: only the Batch service agent publishes, and never a job's own account. There a message sets no `look_at`: it makes the worker read the named job from Batch, if the app admitted that job, and only what Batch answers is booked or ends the job ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)). Its pushes to the service are signed as `ge-refinement-push`, one of the three accounts granted calls to the service (the deployer's release role also allows them). Declared and read by nothing yet: `se-sandbox-events` (`infra/sandboxes/events.tf`, STA-1161) and `se-sandbox-build-logs` (`infra/sandboxes/build_events.tf`, STA-1189), where each sink's writer identity publishes and the sandbox launcher account subscribes. The dedicated `ge-dev-sandbox-baker` account (for the `ge-sandbox-base-bake` Cloud Run job) holds `roles/pubsub.subscriber` on `se-sandbox-host-bake-events`, which receives the shared sandbox VM lifecycle stream from `se-sandbox-events`. |

## Confirmed and documented controls

| Control | State | Evidence and limit |
|---|---|---|
| Provider-independent `Principal`, roles, and capabilities | Implemented | `packages/ge-core/src/ge_core/ports/identity.py`; does not itself authenticate production users |
| Development identity accepts `X-Dev-User` and guessable local keys | Implemented, local-only | `packages/ge-core/src/ge_core/adapters/dev_identity.py` explicitly calls it unsafe on a reachable network; `Settings.dev_header_is_local_only` (`packages/ge-core/src/ge_core/config.py`) refuses `dev_header` at startup unless the configured environment explicitly names `local`. The label does not validate the bind address or request peer. The browser bridge refuses the header (403, PR 277). A loopback or peer-address guard is Required (TM-01) |
| A laptop or worktree stack starting workflows in production's Temporal namespace | Implemented (main VM layer 3) | `Settings.local_temporal_is_loopback` (`packages/ge-core/src/ge_core/config.py`) refuses a non-loopback `GE_TEMPORAL__ENDPOINT` at startup when `environment_name` is `local` (D6), so a local stack's dispatcher, sweeps and workflows run against the local dev server only; the hosted server also demands a per-process client certificate. Like the `dev_header` guard it keys on the `local` label, so beast's production orchestrator names `prod` with OIDC identity (`infra/beast/env.example`). `test_config_factory` covers loopback, hosted and deployed endpoints |
| OIDC identity plus durable, hashed CLI/CI API keys (ticket 402) | Implemented | A build that signs people in verifies RS256 tokens against a pinned issuer/audience; this repository has no token check since STA-1061 slice 1.17 and refuses to start under OIDC without that build's provider (`build_identity_provider`). `services/api/src/ge_api/services/api_keys.py` issues `ge-sk-<prefix>.<secret>` bearers, stores only a salted SHA-256 hash plus the lookup prefix, compares with `hmac.compare_digest`, and rewrites `last_used_at` through one conditional `UPDATE ... WHERE last_used_at IS NULL OR < cutoff` (`stamp_last_used` in `services/api/src/ge_api/services/last_used.py`) so concurrent requests produce a single write. `packages/ge-core/src/ge_core/adapters/factory.py` wires the key authenticator only onto the OIDC provider; the operator CLI (`ge-ingest users api-key issue/revoke`, `set-role`) issues, expires, and revokes keys, and refuses issuance under the `dev_header` backend or for a user whose sole identity has been tombstoned by the WorkOS deletion feed. |
| API resolves identity before route authorization | Implemented | `services/api/src/ge_api/deps.py`; individual owner/capability predicates still require continuous review |
| Live workflow steps are written only with a key made for that workflow (STA-1139) | Implemented | `_require_workflow_key` (`services/api/src/ge_api/routers/workflows.py`) compares the key's `api_keys.workflow_id` with the path before the batch route reads the body, and answers the same 403 for another workflow's key and a workflow that does not exist. Ending a run also takes the owner's browser session; anyone else signed in gets 404. Text the sender picks reaches an object path only as the lane, which `clean_lane` holds to one folder name, and as up to 8 letters, digits or `-` of a session id. The server masks known credential shapes again before storing; a secret of no known shape is stored as sent and shown to everyone the workflow is shared with |
| The refinement service's calls reach the API from the internet with no session (STA-1381) | Implemented; off until both account settings are set | The relay `web/src/app/api/internal/refinement` passes on fifteen POST routes and nothing else under `/internal`; `web/src/proxy.ts` lists the same fifteen. `refinement_caller` (`services/api/src/ge_api/services/google_callers.py`) is the only door: Google's signature and expiry, the app's own origin as the audience, and one of two account emails. Google's keys are kept as long as its own answer allows and callers share one fetch, so a forged token makes no call to Google once the keys are there. A GitHub token goes out only when a second look, after GitHub answered, finds everything it was made from unchanged. All jobs share one of those accounts, so a job also sends its own key, which `services/refinement_jobs.py` compares with the stored SHA-256 through `hmac.compare_digest`; a wrong key reads like an unknown job. A stolen key and account token together still get that one job's repository token and its roles' model access until the job ends (TM-40); the repository token can push only if the service admitted the job to write and the workflow still exists, and then to any branch that GitHub's own rules leave open to the App, for up to an hour, so an owner should protect the main branch; whether that is accepted, or the API makes the pushes itself, is decided with TM-40 before the routes are switched on. The token the service alone may ask for a workflow, with no job, also reads that repository's pull requests; a job's read token does not. The service alone may also ask which CLI, model and effort a workflow's owner picked under Settings, Plugins; the answer names no credential. The two notice routes (STA-1390) return nothing and carry ids only: a job's go to the workflow and person it was admitted for, whatever it sends, so a stolen key can at most make those pages read again. The run route (STA-1420) answers a job alone, never the service, with a Google token that reads the objects of the one run it was admitted for and lists nothing (`GcsNamedObjectStore.lend` in `packages/ge-core/src/ge_core/gcp_batch/objects.py`). Nothing can end that token; it lasts an hour at most. The lane in Google's rule is a name a person chose, so it is written as quoted text; `test_folder_token.py` holds a lane with quote marks to its own folder. The database route (STA-1431) answers a job alone too, with the connection its workflow's owner saved for the job's lane or for the workflow, password included; the job names no run, lane or workflow (`services/workflow_databases.py`) ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)). The job-only Linear route permits scoped issue reads and fixed automated phase comments under [ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 19. A job can disclose issue text it receives. The MCP route (STA-2051) has no handler in this repository, so the API answers it with 404 unless a build adds one; on it alone the relay also forwards `Accept` and the `Mcp-` headers ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 22). The job-only eval-inputs route (STA-1877) verifies selected ended workflow runs for admitted read-only eval jobs (`builder` role, `EVAL_PLUGIN`) under [ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 20, returning verified identity, UTC run times, and nullable historical refs with no credentials, trace steps, live board data, or signed URLs. The session route adds to the one run kept of the calling job and answers with that batch's receipt alone ([ADR-0099](../adrs/adr-0099-refinement-sessions-kept-for-the-admins.md), TM-41). The relay hands a session's batch, up to 64 MB, on as it comes, so the API checks the caller before it reads and counts it; of any other call the relay itself reads at most 256 KB |
| Published task decoder waits release request database connections | Implemented | Both `GET /tasks/{task_id}/tree` and `/file` copy the visibility-authorized immutable manifest digest and close their read-only session before shared manifest admission (`routers/tasks.py`, `services/task_tree.py`). `test_task_tree_pool.py` (deleted in STA-107) blocks the real decoder behind two authenticated requests in a two-connection pool and verifies an unrelated database request still completes. This isolates decoder waits from the pool; it adds no workload quota or aggregate memory cap. The two committed-eval reads (STA-1875, `services/eval_tree.py`) likewise commit before they ask GitHub, and hold no connection while a file is read and masked; `test_eval_tree.py` checks it at each GitHub request. |
| Opaque filesystem secret references with mode 0700 directory, mode 0600 files, atomic writes, and reference validation | Implemented, local-only | `packages/ge-core/src/ge_core/adapters/local_secrets.py`; plaintext remains readable to the process owner |
| Vendor CLI model lists (`codex`, `agy`) run each call in a fresh 0700 home under `Settings.cli_home_root` (`secrets_root/cli-homes`) with an allowlisted environment; the only file is the user's own sign-in at 0600, and the home and process group are removed on exit, timeout or cancel | Implemented (2026-10-02) | `packages/ge-core/src/ge_core/cli_listing.py` `list_with_cli` and `packages/ge-core/src/ge_core/pinned_clis.py`; the in-process API catalogs that ran a signed-out codex are removed, and the binaries are the image's baked newest releases, digest-checked at build (`ge_core/baked_clis.py`). The main VM listing sweep, enabled by `GE_CLI_MODEL_LISTING_ENABLED`, and an isolated worker using its own loopback `ge_test_dev_<user>` database (`ge_worker/cli_model_listing.py`) run the image's baked codex and agy in the same kind of home with the user's own sign-in, codex included: it refreshes a subscription due within an hour first and writes back a rotated sign-in, and it records a result only while the credential is unrevoked and still holds the secret it listed with; each sweep first removes the homes older than ten minutes that a killed run left (`pinned_clis.sweep_homes`), so a crash leaves a seeded sign-in on disk until the next sweep at most. The API now only reads those stored lists: `build_model_catalog_service` builds no CLI catalog for a `USER_LISTED` row, so no API process runs a vendor CLI |
| KMS-backed general BYOK secret store | Implemented | `build_secret_store` returns `KmsSecretStore` for `GE_SECRETS__BACKEND=kms`: one AES-GCM-sealed object per secret in the vault bucket, its data key wrapped by Cloud KMS, both bound to the reference (`packages/ge-core/src/ge_core/adapters/kms_secrets.py`); the main VM and `.env.local.example` select it |
| Task archive visibility | Implemented | `GET /tasks/{task_id}/archive` requires the same visibility as task detail and returns the same 404 for an absent or invisible row. It touches CAS only after authorization, streams a private, no-store response, and closes the verified reader on failure or disconnect. See [task bundle downloads](task-bundle-downloads.md). |
| Agent/grader phase separation and phase-scoped credentials | Documented | ADR-0004 and the GCP Batch architecture; deployment evidence must prove the image, IAM, secret, and handoff configuration |
| Content-addressed local/GCS storage, digest verification, and non-symlink materialization | Implemented | local and GCS storage adapters; availability and authorization around the bucket remain separate controls |
| Evidence identity, HMAC/digest checks, replay handling, and symlink-resistant reads | Implemented as checks; the Docker lane cannot pass them | `packages/ge-core/src/ge_core/harbor/evidence.py`; keys and authoritative status transitions remain high-value dependencies. The host END reader verifies the exact reward bytes against the recorded digest before parsing JSON. The sanitized HMAC is checked afterwards. No production code writes the state files `host_attested` needs, so every platform Docker-lane trial is stamped `invalid / verifier_isolation_unproven`. Since 2026-10-19 no stamp but `absent` keeps a graded run out of benchmark lists, counts, the leaderboard or run-group cohorts (`trial_policy.counted_evidence`): the checks still run and label the trial, but a hash, identity, receipt or `batch_*` refusal no longer hides its score. Ingest reads that stamp's verifier files only when the shim's rotation receipt shows the verifier folder was replaced before grading (`evidence._rotated_before_grading`), or when the task shares its verifier on purpose; an agent-planted criterion or error file in an unrotated folder is still not read (`test_r4a_agent_preseeded_evidence_is_not_authoritative`). |
| Public self-hosted endpoint SSRF controls | Implemented for discovery probe; Required for model traffic | HTTPS-only validation, public-address resolution (`address_is_public` in `ge_core/models/self_hosted.py`, rejecting non-global, multicast, reserved, scoped IPv6, NAT64 `64:ff9b::/96` and `64:ff9b:1::/48`, IPv4-compatible `::/96`, SIIT `::ffff:0:0:0/96`, and site-local `fec0::/10` addresses across self-hosted endpoints, API proxies, workflow databases, and OpenRouter URL/resolution checks), pinned-IP probing, and redirect refusal protect discovery. LiteLLM subsequently re-resolves the hostname, so serving remains dependent on an enforced gateway-host egress policy or a pinned-IP serving transport. |
| Exact direct dependency pins and 7-day package release cooldown | Implemented | `scripts/check_dependency_policy.py`, Python `exclude-newer`, and pnpm `minimumReleaseAge`. The script accepts exact npm and pnpm package-manager versions and polices only manifests git tracks (`git ls-files`), so ignored runtime data in a checkout (`.ge-data` task bundles, a vendored `.harbor`) is outside the fence; outside a git work tree it falls back to walking the directory |
| Output and exact-secret redaction | Implemented in multiple read/stream paths | Redaction is defense in depth, not permission to put secrets in output; new artifact paths must opt in correctly |
| Live relay from the batch VMs (414, read path reshaped by 445) | Implemented per read; stream admission Required | `packages/ge-core/src/ge_core/live_relay.py`: the VM pushes scrubbed step batches, meta, a trial index and a bounded log tail under `jobs/<job>/<phase>/live/`; `LiveRelayReader` in the API (`services/api/src/ge_api/services/trial_stream.py`, `job_logs.py`) reads them per request under `MAX_BATCHES_PER_READ` (64), `MAX_READ_BYTES` (32 MiB), `MAX_DISCOVERY_NAMES` (4,096) and the per-object caps, stops at an unreadable batch (`stalled_at`, streamed as degraded) and starts over on a step-1 batch or a boundary object (`restart: true`, ticket 450, covering a retry that dies before its own first step). No cap on concurrent relay-backed streams per viewer or job and no per-job read rate was found in this review. `packages/ge-core/tests/test_live_relay.py`; `okf/architectures/two-vm-gcp-batch.md`. |
| Live and terminal transcript files are bounded on read (414) | Implemented | `packages/ge-core/src/ge_core/live_trajectory.py`: no limit on a step or a batch (a message is never cut, dropped or replaced by a note); the live stream file is bounded at 64 MiB, measured 2026-10-14 at 99 ms per publish and 2.2 GiB peak RSS for 64 MiB of 20 KB steps, and past it the view pauses ("live view paused; full text when the run ends") while the full text arrives from the sealed trajectory; each live update finds the last batch in the stream's last 1 MiB and reads the whole file only when none is there (STA-1581, 2026-12-24), while an append still checks every record and applies the [native cursor replay checks](../runbooks/worker-loop.md#implemented-path-source-checked-2026-09-25); 64 KiB meta, 4,096 output entries, 256 live streams per job; `services/api/src/ge_api/services/job_logs.py`: 256 KiB log tail, 32 MiB source, 16 MiB manifest, 128 log files, a read-admission gate. |
| Console rendering (414 layer 4) | Implemented | `web/src/data/hooks.ts` converts every step whole: no per-step character cap, no row caps, no refusal of a large trajectory. `web/src/modules/transcript-viewer/module.tsx` masks credential-shaped spans with `redactSecrets`: a row's name when the row mounts, open or not, and a body when the body mounts (an opened row, the final answer, prose or raw output). Its prose goes through `web/src/components/ui/prose-text.tsx`, which loads no image the text points at and shows prose over 64 KiB (`web/src/lib/prose.ts`) as plain text, because markdown measured 22 s at 500 KB. The saved-trace viewer masks tool arguments, results, messages and thinking in `deriveRun` (`web/src/lib/atif.ts`) when it derives the run, and its thinking row goes through the same renderer once opened. A 25 MB result expands in 1.7 s and 3,000 rows mount in 0.6 s (dev build, Chrome), so no further budget exists; the worst-case `redactSecrets` input measured 0.5 s at 25 MB in Node. A failure-mark predicate reads a result's two ends in place; `trajectory-turns.ts` groups raw chunks in linear time. TM-15 (a budget before conversion) is retired: nothing was found that needs one. |
| Runner-image toolchain contract, per-job code and signed replacement preparation (PR 599) | Implemented in source; production signer isolation must be provisioned | `runner_contract.py` finds the checkout and reads its source commit from `.git`, which a worker pairs with its contract once per process at startup (git runs only if those files are unreadable, and a checkout whose commit cannot be resolved fails with git's real cause, never as a deployed install) and compares the Harbor, requirements, bootstrap and recipe labels when the worker contract is known; missing or differing labels are repairable refusals. Readable configured-image entrypoints must exactly match the provider bootstrap. Ordinary readiness may tolerate unreadable registry metadata, but fresh phase preparation holds on inspection faults before capacity or attempts. Temporal prepares replacements from a clean committed snapshot; adoption verifies signed v2 receipts against public trust outside Temporal. `runner_bootstrap.py` verifies per-job wheel bytes before pip. Runner signing has a dedicated worker/queue; catalog workers reject signing configuration and require a separate registry scope. The existing Temporal host is separate from catalog Docker and runs no local Docker daemon; source execution uses fresh managed workers. Settings reject an explicitly configured controller account that equals the managed-build account. Restricted controller/build identities and deployment checks are described in [the rollout procedure](../../infra/runner-builder/README.md). |
| Uploaded and imported files are checked for credentials | Implemented | `ge_cli_core.secret_scan`, shared with `se push`, runs on every stored write path before anything indexes it: `POST /bundles`, `POST /skill-overlays` and upload session finalize (`check_upload_secrets`; finalize scans every file, skipped ones included), repository imports (`repo_imports.import_task`, which takes the same `allow` globs from the repository's `[scan]` table; a pointed file is judged by the verdict recorded for its digest, `flagged_stored`), analyses of a round, run group or jobs (`analyses.store_analysis`), draft file writes (`authoring.write_draft_file`), compile file mutations (`authoring.compile_draft`) and the files a private save changed (`private_versions._changed_files`), the last three through `check_written_files`. Nested archives are not opened on the server; each is one finding, except in a repository import, which reads the owner's own repository into private versions and so skips the archive finding, whatever `[scan] allow` lists (`check_upload_secrets(archives=False)`). Review approval is not checked at mint, and files inherited unchanged rest on their base's check. |
| Per-user model listing, usage checks and key validation are bounded by in-flight slots; registered credentials are not (424, 41) | Implemented | `services/api/src/ge_api/routers/settings.py` runs four account listings and one usage check per user at a time, and four of each per process. The listing limits are there for other people's connections: with no slots, 39 lists asked at once made another person's read wait 664 ms at the median, and with them 187 ms (local stand, 2026-12-24, STA-1545). One user can fill all four process slots; that user's later lists wait at their own slot, so another user's list is next in line. Three per user was slower (the last of 13 lists after 447 ms, against 407 ms with four). They also bound a provider with no stored list, which a listing would ask live. A request waiting for a slot holds no database connection. It validates one key per user at a time and four per process, and keeps no verdict between requests, so every submission of a key that registration probes, even a rejected one sent again, asks the provider again; those slots are the only bound on that traffic. `validate_credential_material` in `services/api/src/ge_api/services/credentials.py` probes only compute credentials and API keys for gateway-only providers; any other key takes the slot and returns without calling a provider. Saving a key and replacing one both commit their duplicate check before they wait for a slot, so a submission waiting on the provider holds no database connection. A model-list refresh is bounded by its stored queue: `request_listing` in `services/api/src/ge_api/services/user_cli_models.py` keeps one waiting request per group however often it is asked, and parallel refreshes of one group wait on its row lock, which covers only that queue write and no provider or VM call. The per-user windows of 30 listings and 30 usage checks a minute, and the 15 s validation cache, were removed on 2026-11-19 (ticket 41): no incident required them (Code rule 12) and they held user data in process memory (Code rule 13), so a rate limit became a concurrency limit. The number of credentials a user can register has no limit: the 20-credential cap was removed on 2026-11-09 because no incident or measurement required it. |
| Subscription-routed runs carry a user-set concurrency cap (429) | Documented | `services/api/src/ge_api/services/agents.py` (`subscription_max_concurrency_default`); admission semantics per `okf/architectures/run-submission.md`. |
| LiteLLM management origin separated from the public runtime facade (357) | Documented | `okf/architectures/platform-gateway.md`: the management origin requires the master key; the runtime facade holds no secrets. Deployment configuration not inspected. |
| Saved logins for a package's own `start.sh` (STA-1585) | Implemented | Only the person who added a version may run its `start.sh`, and only when every unreviewed, non-benchmark ancestor in its fork lineage is owned by that same person (`start_sh_refusal_for_subject`, `start_sh_refusals_for_subjects`, `start_sh_refusal_for_job`, and `contributor_authored_lineage` in `services/api/src/ge_api/services/owner_trust.py`; no admin exception), because the launcher drives the run machine's Docker. Enforced on `POST /jobs`, package run-group admission (`run_groups.require_package_selection`), package retries (`jobs.start_sh_retry_refusal` from `retry_agent_job` and `run_group_retries._create_run_group_attempt_replacement`), `GET /tasks/{task_id}/start-env`, and worker defense-in-depth before `_require_job_compose` and `resolve_start_env` (failing unstarted with `failure_reason="environment_configuration"`). The request names saved credentials by id. The worker's `resolve_start_env` reads each for the job's submitter, so another user's id fails the launch. The values reach the machine in the per-job secret payload and are written to `.env` at mode 0600 in the package's private folder, which is not shipped and is removed with the container. They are in no Docker argument, response or stored job row. For a proxy on a private network the launcher gets a key that opens any model of that one saved proxy while the run is running (`kind="start_sh"`, `services/api/src/ge_api/routers/cli_proxy.py`). That is no more than the same person's public proxy login gives a launcher, which gets the proxy's own key. The launcher itself can read and print them: exact-value masking covers its logs, and nothing stops the person's own script from sending them elsewhere. |
| Phase-scoped credentials on the batch lane | Implemented | GCP's combined per-job payload reaches only the trusted host-network runner; `LocalHarborRunner._credential_channels` gives the contributed agent container only the agent role and the verifier only the judge role. A task's Compose services take the judge slice in both phases: Compose substitutes a name wherever the task's file writes `${NAME}`, so a service that names one holds the judge credential on the agent VM. A `start.sh` launch that our grader grades is the exception (STA-1597): its script controls the agent VM, so the judge's login stays in a second secret that only the worker may read until that phase's Batch job has ended. Another job on the shared account can read it while the grader runs, as any job's (TM-27). Harbor's own environment stays an allowlist with no `HOME`; it resolves `~` through the uid's passwd entry (`/home/ge` in the control-plane image), and that home holds only Harbor's shared download cache, not a boundary between jobs, which already share one uid. Unless its task sets `[metadata.ge] privileged_environment = true`, the contributed container is bridged, cannot reach VM metadata, and cannot request host namespaces, privileges, capabilities beyond Docker's default set, devices, or the Docker socket through task Compose; an opted-in environment may run `privileged: true` services on a wholly public network, which control the VM, so the metadata guard does not contain them (TM-27), or `runtime: sysbox-runc` services, which maps container root to an unprivileged host user and sees no host devices (measured once on the Batch image, not a proof of isolation) (TM-27). Since 2026-10-02 it may use Compose-made bridges (`internal`, `driver: bridge`, aliases), `network_mode: none` or a sibling service's namespace, and `extra_hosts` naming no metadata or link-local address; a local reproduction of `METADATA_GUARD` blocked each of those forms. Import checks Compose structure and opt-in. Launch also checks privileged agent and verifier approval (TM-27). A separate GCP payload per phase remains useful defense in depth, not a prerequisite for result comparability (TM-27). Since 2026-10-12 a task Harbor cannot regrade (`[[steps]]` or a shared verifier), and since 2026-12-07 (STA-571) a multi-sandbox team job (`team-agent`, which isolates each hub and agent container in its own egress-sidecar network namespace over per-agent `--internal` hub links via `ge-docker` and grades hub repo/board state in place), grades in place on the agent VM, as `harbor run` does: its verifier, with the judge role, runs there, inside the agent's own container when the verifier is shared (or on the hub for team runs), so the phase split does not apply to it (`two-vm-gcp-batch.md`). Since 2026-10-29 a saved task secret (`TASK_SECRETS`) joins the verifier channel under the key a task declares, or Harbor's host env when the task declares it in `[environment.env]`; the worker applies the raw judge admission rule before reading a required saved token ([ADR-0066](../adrs/adr-0066-grader-credential-boundary.md)). Since 2026-11-21 (#2527) a saved API key never enters the verifier as a task's default judge (the job names no `REWARDKIT_JUDGE`): the worker routes the one model every rubric names on the key's own-key gateway route, so the verifier holds a per-job key revoked when the job ends, drops the key when no rubric names a judge, and refuses the launch when no single route serves it. A CLI judge's sign-in, and an API key a named CLI judge runs natively, still reach the verifier. Since 2026-12-10, `LocalHarborRunner._credential_channels` withholds `spec.gateway_runtime` from `verifier_env` (and transitively `_service_channel`) when no gateway judge uses it, and `scrub_materials` includes `task_secrets` values meeting the scrubber's length/variety floor (`MIN_CREDENTIAL_LENGTH`/`MIN_DISTINCT_CHARACTERS`) plus nested JSON tokens so Batch VM live previews mask opaque task secrets by exact value. |
| Role credentials reach Harbor over a one-shot pipe, never argv or its ambient environment | Implemented | `ge_cli_core.harbor.supervisor` runs both the worker's launch (through `ge_core.harbor_process`) and `se`'s gate rungs. Its argv names credentials only by owner-only channel file paths. It reads and unlinks the agent and verifier channels, then gives Harbor its job config through an inherited pipe. Task authors control `[environment.env]` and `[verifier.env]` interpolation, so credentials stay out of Harbor's ambient environment. Values on `--ae`/`--ve` would show in argv to every process of the worker's account, and they fail for large or multi-line Codex auth JSON near the OS argument-size limit. Harbor's persisted `config.json` records placeholders through its sensitive-environment serializer. The service channel alone stays on disk until Harbor exits, because each Docker environment reads it as Harbor builds one. The worker's OS account remains the trust boundary: another process of that account can read the supervisor's memory or race to read a channel before unlink. Role isolation protects submitted tasks and containers; it does not sandbox mutually hostile worker daemons that share one Unix identity. |
| A task's Compose services receive only the run's judge | Implemented | `LocalHarborRunner._service_channel` keeps `SERVICE_CHANNEL_NAMES` from the verifier channel, and `GuardedDockerEnvironment._compose_process_env` adds them to `docker compose`'s environment only. Compose substitutes `${NAME}` anywhere in the task's file, so a task author can still write a name into `main`'s own `environment:`, a `command` or `build.args`; no refusal stops that (decided 2026-10-30, and the same author's verifier already receives these values), and a service image is trusted as a verifier image is. |
| Results live in the bucket and database; a batch job's local tree is an ingest slice (445) | Documented | `okf/architectures/run-submission.md` and `okf/architectures/content-addressed-storage.md`; the finished-page read racing the scratch discard is open as ticket 449 (PR 442). |
| OpenRouter catalog fetch fails closed (ticket 169) | Implemented | `packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py`: no row count caps the list, and the provider lists have no model-count or page-count bound. No provider catalog fetch caps its response body since 2026-10-31: CheaperInference's 2.7 MiB list had failed every sync on that cap since 2026-10-24. Each fetch still reads only the provider's registered host, within its timeouts. A paged catalog (Anthropic, Google) ends as `invalid_response` when a cursor repeats, and as `provider_timeout` when one 30 s deadline over the whole listing passes. The self-hosted probe keeps its 2 MiB body cap because a user names that host: without it, a server streaming forever or a gzip bomb fills the API process's memory in `probe_now`, which has no whole-probe deadline of its own (headless review, 2026-11-28). It keeps at most 512 models (`_MAX_MODELS`), ordered by id, because each listed model is a serial gateway registration, and skips a model id over 2,600 bytes because the id is half of `endpoint_models`' primary key and a Postgres btree row holds 2,704 bytes. A name, build, format, reasoning style or effort label a server reports is ignored past 100 ASCII characters (`MAX_REPORTED_TEXT` in `ge_core/models/quantization.py`, Codex security review 2026-11-28: a contributor's server could return ~2 MiB of them, retained in `endpoint_models` across create, refresh and revoke), and a name falls back to the model id. No JSON depth has a bound, and what a model carries onto every job route (load settings, extra arguments, reasoning style, effort levels, default effort) is kept to 32,768 UTF-8 bytes, and a model over it is listed with its build, states no effort tiers and cannot launch until a refresh finds it within the budget (Codex security review, 2026-11-28: about 2 MiB over 500 routes is 950 MB of writes per launch). Since 2026-09-30 one row whose schema or price fails is dropped alone and counted in a warning; a body nested past the JSON parser's recursion limit, duplicate ids, a body with no usable row and a refresh dropping more than max(5, a tenth) of eligible rows still fail closed, and `prepare_run` refuses a dropped row as unavailable, so no unpriced route reaches the spend check. `GET /agents/openrouter/models` (`services/api/src/ge_api/routers/agents.py`) paginates the retained snapshot with a server-clamped `limit`. |

## Threat register

Likelihood and impact use a 1–5 ordinal scale. Score is their product: Low
1–4, Medium 5–9, High 10–14, Critical 15–25. These are conservative current
residual estimates after confirmed Implemented controls only; an unverified
Documented control or future Required control does not reduce a score. Scores
prioritize review and do not prove exploitability. `Review by` is intentionally
short for open Critical and High items.

| ID | Category | Scenario and impact | Existing treatment | L | I | Score | Disposition / owner / review by |
|---|---|---|---|---:|---:|---:|---|
| TM-01 | Spoofing / privilege | A remotely reachable deployment trusts `X-Dev-User` or a guessable key, allowing admin impersonation and total tenant compromise. | Implemented: RS256 OIDC verification against a pinned issuer/audience, and durable salted-hash API keys layered only onto the OIDC provider (ticket 402); `dev_header` requires an explicitly configured `GE_ENVIRONMENT_NAME=local`. The fallback label used for logs and deployment selection cannot authorize it. The label does not validate the bind address. The browser bridge refuses the header (403). The bridge also forwards a caller-presented `Bearer ge-sk-...` unchanged when the request carries no WorkOS session (2026-10-08, `se push`); the API verifies it as for any key, the origin check is skipped only for that header because it is not an ambient credential, a browser cannot send it cross-site without a CORS preflight the bridge never answers, and a session always wins over a presented key. Users create, list and revoke their own keys in Settings (2026-10-08): those routes accept a browser session only and refuse a key-prefixed bearer (403), so a leaked key cannot mint more; creation is limited to 5 an hour per user, with no limit on how many stay live, and every create and revoke is audited in `api_key_events`. | 2 | 5 | 10 High | **Verify before hosted use, and Required**: bind the `dev_header` backend to loopback or the request peer rather than a label; a successful real WorkOS sign-in, a key-issuance/revocation drill against a live deployment, and TM-24's deployment-provenance controls remain unconfirmed. Owner: Identity. Source reviewed 2026-12-01. Review by 2027-03-01. |
| TM-02 | Authorization / elevation | A valid user substitutes a task, job, group, credential, endpoint, artifact, or dataset ID belonging to another user. | Principal/capability dependencies and owner-scoped service queries exist on reviewed paths. | 3 | 5 | 15 Critical | **Mitigate**: centralized authorization policy plus negative cross-tenant tests for every read/mutation/stream/download. Owner: API. Review by 2027-03-01. |
| TM-03 | Information disclosure | BYOK material is read from local plaintext storage (file backend) or an unsealed copy, copied into the wrong phase, returned in an error or telemetry capture, or retained after revocation. | Opaque refs, private modes, atomic deletion, scoped materialization, and scrubbers. The hosted store is KMS envelope encryption; vendor-side deletion evidence is absent. Since 2026-12-07 (STA-576) the commit that replaces or revokes a secret has it deleted, with retries, instead of leaving a refreshed sign-in's old copy to a weekly sweep (`temporal-orchestration.md`, Gateway cleanup). Since 2026-11-15 every route serving a trial's files masks the run's live saved keys by exact value along with shape patterns (`run-submission.md`), with an opaque-key test per route (`test_every_file_route_masks_the_runs_opaque_credential`); since 2026-12-01 (STA-115, principal decision) revoking or deleting a credential no longer withholds a finished run's transcript, grading details, logs, or files (only a genuine vault or database outage answers 503; text from an opaque removed key without a known prefix is accepted residual and no longer masked by exact value). Since 2026-12-01 (STA-154) a gateway route row whose job id does not match still contributes that route's secret to the scrubber, and a regrade whose source agent job is missing falls back to its source and grading owners' live and revoked vault keys plus shapes and is still served (the principal's withhold choice remains open). Every gateway role column registered in `_SECRET_REFERENCE_COLUMNS` (`secret_ref`, `judge_secret_ref`) and every `PluginRunGatewayRoute` role for the job is collected once per scrubber via `gateway_redaction_materials` (`job_logs.py`) across both worker ingest/live previews and API read paths before route release deletes the virtual keys from the vault; reads after release no longer find the deleted secret (the token is already revoked on LiteLLM and `SHAPES` still matches standard token prefixes). | 3 | 5 | 15 Critical | **Mitigate**: per-role grants on the KMS key and vault bucket, TTL, verified local and telemetry-provider deletion, exact-secret leak tests. Owner: Credentials. Review by 2027-03-01. |
| TM-04 | Credential lifecycle | Concurrent refresh/revoke/run operations reuse an expired token, overwrite a newer refresh token, or leave a job with revoked material. | Credential health and revocation state are modeled; complete refresh serialization is not assumed. | 4 | 4 | 16 Critical | **Mitigate**: single-flight refresh, compare-and-swap token generation, provider-aware expiry, revoke fan-out, and audit events. Owner: Credentials. Review by 2027-03-01. |
| TM-05 | Prompt injection / excessive agency | A task, webpage, MCP response, document, or tool output instructs an agent to exfiltrate credentials, attack infrastructure, or corrupt results. | Single-agent, team-seat and Harbor checker agent logins remain available to their agents on unreviewed forks. The raw judge and task token checks do not protect those logins from a malicious task or prompt. Since STA-101 the agent phase's gateway key no longer reaches the judge alias, except on a route submitted before that change (TM-26). Since 2026-11-21 Harbor removes a Muse or Cursor sign-in file once the CLI ends, so the verifier cannot read it; the agent phase still can, because the CLI reads it (harbor-patches#107). `nested_secrets` (`scrubber.py`) gives each scrubber the whole sign-in file and every credential-shaped string held directly as the value, or a list item, of a sensitive or token-named key in it (a `token_expiry` or `token_type` value is not one, but a `token_uri`, `token_url` or `token_endpoint` value is read whatever URL it holds, as a key may sit in its path, and is collected once it passes the same length and distinct-character check as any other value), so a task that prints one bare token is masked even when the token has no known prefix or JWT shape: the Batch VM's live publication (`scrub_materials`), the worker's live preview and its terminal ingest, which persists a run's artifacts (both through `_scrubber_over`), and the API's retained-log and file reads (`scrubber_for_materials`) all take it from there, for every file credential kind. The literal scrubber masks a token as given and in its JSON-encoded forms, not a URL-encoded, base64, hex, split or reversed copy, so a task that reads the file while the CLI runs can still print one. Since STA-673 every scrubber masks a sign-in file's base64 copy (`_encoded_secret_forms`). A Codex run gets its sign-in as plain JSON and also as standard base64 (`CODEX_AUTH_JSON_B64`, from `env_for`). Before STA-673 only the Batch VM's live publication masked that copy. Rows ingested before STA-673 are not scrubbed again when read; for example, stored criterion rows are served as written (`trials.py` grading read). Any other base64 or encoded copy a task makes itself is still unmasked; only routing model traffic through a proxy so a sign-in never enters the sandbox (TM-30's open item) closes that, an accepted residual. | 5 | 5 | 25 Critical | **Mitigate continuously**: least-privilege tools/network, no grader secrets, explicit egress policy, hostile fixtures, and phase isolation. Owner: Runtime. Review by 2027-03-01. |
| TM-06 | Tampering / reward hacking | The agent reads hidden tests/gold answers, alters verifier code, or forges a score/evidence record. | Two-phase design, CAS digests, evidence binding/HMAC, clean grader design; the GCP Batch lane runs the agent and the grader on fresh VMs; with a known worker contract, runner preparation refuses missing or lagging contract labels and readable entrypoints that bypass the provider bootstrap (TM-17); role channels and the contributed-container boundary keep the GCP judge credential out of the agent phase (TM-27). | 4 | 5 | 20 Critical | **Mitigate and prove**: deployment-level isolation tests, attested image identity, negative forged-evidence tests, and no same-VM production fallback. Owner: Evaluation integrity. Review by 2027-03-01. |
| TM-07 | Improper output handling | Agent/model-controlled Markdown, JSON, filenames, logs, URLs, or terminal sequences trigger XSS, command injection, unsafe downloads, log deception, or parser confusion. | Schema validation, download-name sanitization, bounded/scrubbed stream paths exist; the console renders every transcript whole, mounting a body only when its row expands and masking credentials then, with linear-time grouping (414 layer 4). | 3 | 4 | 12 High | **Mitigate**: context-aware escaping, inert rendering, strict schemas, no shell interpolation, control-character stripping, adversarial UI/API tests. Owner: Web/API. Review by 2027-03-01. |
| TM-08 | Artifact traversal / resource exhaustion | A crafted task/archive uses traversal, symlinks, device files, decompression bombs, huge counts, or race swaps to escape materialization or exhaust disk/memory. | Path identity checks, symlink refusal, tar data filters, digest verification, some count/size bounds; live transcript files and relay objects are read under fixed byte and count caps. | 3 | 5 | 15 Critical | **Mitigate**: uniform extraction policy, compressed/uncompressed quotas, filesystem quotas, fuzzing, TOCTOU tests. Owner: Storage/runtime. Review by 2027-03-01. |
| TM-09 | SSRF / lateral movement | A user endpoint or provider base URL reaches metadata services, loopback, private networks, or a rebinding target. | Self-hosted public route validates HTTPS/public IP, pins the discovery probe, and refuses redirects; relay is preferred. The LiteLLM serving path can re-resolve the hostname and therefore still requires gateway-host egress enforcement or a pinned-IP transport. | 3 | 5 | 15 Critical | **Mitigate continuously**: apply one egress dialer to every user-influenced URL and test IPv4/IPv6, DNS rebinding, redirects, and proxy env. Owner: Gateway. Review by 2027-03-01. |
| TM-10 | Route/credential confusion | Model aliases or harness rules bind the wrong provider, credential owner, protocol, or upstream model, leaking a key or invalidating evaluation identity. | Typed provider/credential models, capability catalog, retained route proofs, model aliases; the resolved gateway channel is frozen into the job at submit (233b, PR 291). A self-hosted model's name is its server's own id under the fixed `self-hosted/` namespace, which no provider row uses, so a server cannot name itself a platform model; that id is self-attested and proves no weights. Since STA-101 a fresh run's judge alias is on a judge-only key, not the agent's (TM-26). | 4 | 4 | 16 Critical | **Mitigate**: immutable per-run route snapshot, exact upstream identity evidence, deny ambiguous aliases, cross-tenant/provider mutation tests. Owner: Gateway. Review by 2027-03-01. |
| TM-11 | Sensitive data egress | Private tasks, trajectories, hidden rubrics, personal data, or captured HTTP traffic are sent to an unsuitable model or telemetry provider or retained against policy. | Model-provider selection is explicit; no approved vendor retention, deletion, access, or residency policy was confirmed. | 4 | 5 | 20 Critical | **Mitigate**: classify payloads, fail closed when unclassified, publish provider/retention/residency policy, minimize prompts and telemetry, and record route disclosure. Owner: Security/product. Review by 2027-03-01. |
| TM-12 | Result-state confusion | Transport/infra failure produces a syntactically complete trial, zero reward, or green lineage and is counted as scored success. | Evidence validation and staged status models exist, but acceptance testing has observed misleading states. Since 445 results live in the bucket and database and every failed run is retryable with a named reason; an absent trajectory ends a stream complete, never scored. | 4 | 5 | 20 Critical | **Mitigate**: require meaningful agent output plus verifier authority; separate infra failure, agent failure, void, unscored, and scored; invariant tests from artifact to UI. Owner: Evaluation integrity. Review by 2027-03-01. |
| TM-13 | Repudiation / audit gaps | A privileged action, credential use, run, cancellation, retry, model route, or evidence replacement cannot be attributed to actor and immutable request identity. | Jobs and evidence carry identifiers; comprehensive immutable audit coverage is not assumed. | 3 | 4 | 12 High | **Mitigate**: append-only audit schema with principal, tenant, request/idempotency key, route snapshot, before/after, and outcome; make it tamper-evident (no update or delete grant to the runtime role, hash-chained or exported to write-once storage) and alert on gaps. Today actor records are per feature, not one audit: `api_key_events` (API-key create and revoke), `run_purges` with `run_purge_job_outcomes` (an admin purge's requester, filters, exact job ids and each job's outcome), and `requested_by` or `deleted_by` columns on some rows such as dataset pipeline runs and deleted analysis runs. None is tamper-evident. This list comes from a search of table columns and may be incomplete. Owner: Platform. Review by 2027-03-01. |
| TM-14 | Unbounded consumption / cost abuse | A user launches large fan-out, pass@N, recursive retries, expensive models, or orphaned VMs/reservations and consumes provider/cloud budget. | Concurrency settings, retry policies, cancellation, route budgets, and capacity logic exist; subscription routes carry a user-set concurrency cap (429), gateway launch retries are bounded and backed off (418). | 4 | 4 | 16 Critical | **Mitigate**: tenant quotas, preflight cost ceiling, atomic budget reservation, global/tenant concurrency, retry budgets, hard deadlines, orphan sweeper. Owner: Platform/FinOps. Review by 2027-03-01. |
| TM-15 | Denial of service | Oversized requests, catalogs, streams, task sets, object listings, or slow external services exhaust API workers, DB pools, sockets, or browser memory. | Some pagination, size limits, asynchronous workflows, and bounded streams exist; relay objects and the job-log stream are read under fixed per-request bounds; agent transcripts are not cut and the console mounts a body only when its row is expanded. Not bounded: concurrent relay-backed streams per viewer or job, concurrent job-log reads per viewer (their limiter went on 2026-12-25; a read holds no database connection), and the size of one trace read, which the API holds in memory while it builds the response. | 4 | 4 | 16 Critical | **Mitigate**: admission limits before I/O, timeouts/circuit breakers, backpressure, pagination caps, per-tenant rate limits, load tests. Owner: Platform. Review by 2027-03-01. |
| TM-16 | Cloud control drift | A Batch job is queued/stalled/cancelled remotely while GE says running; fallback/reservation cleanup fails and resources continue billing. | Multi-region/capacity/cancellation lifecycle code and reconciliation exist on GCP; a gcpbatch job holds on the image publish it started instead of failing (422). | 4 | 4 | 16 Critical | **Mitigate**: remote state is authoritative, bounded reconciliation lag, terminal error propagation, kill-all operator control, orphan inventory and alert. Owner: Batch runtime. Review by 2027-03-01. |
| TM-17 | Supply-chain compromise | A new PyPI/npm package, GitHub Action, Harbor release, converter, harness, plugin, or OCI image is malicious or replaced after review. Catalog build scripts may also attack a co-located signing key or Docker daemon. | Exact direct pins, 7-day cooldown and pinned Git SHAs remain. With a known worker contract, missing or lagging runner labels are repairable refusals; fresh inspection faults hold. Readable provider entrypoints must match the bootstrap exactly. Automatic replacements require Ed25519-signed v2 build receipts; catalog publishing, the trusted signing controller and fresh managed runner-build workers have separate roles and registry configuration. Managed worker configuration, an immutable toolchain and restricted build-service-account IAM are required; existing-host activation on 2026-10-04 verified the deployed controller identity, trust fetch, Cloud Build list access and private registry inspection. antigravity-cli installs only a pinned GitHub release checked against its recorded sha256, and the runner admits that digests value only as sha256 entries for the row's platforms (2026-10-02). | 4 | 5 | 20 Critical | **Mitigate continuously**: provision and verify the trusted controller, managed worker isolation, immutable toolchain, private-key denial and runner-only build-service-account permissions before enabling production signing; retain contract/receipt refusal tests, lockfile and transitive review, immutable action/image digests, SBOM, vulnerability response and controlled exceptions. Owner: Build/security. Review by 2027-03-01. |
| TM-18 | Poisoned benchmark/converter | Imported content changes task intent, embeds hostile apps/tools, leaks data, or maps one source identity to deceptive output. | Conversion/import seam, schema/digest checks, private-app ringfence, promotion gate are documented. | 4 | 5 | 20 Critical | **Mitigate**: isolate conversion, no production DB write, signed admission receipt, human review for executable content, provenance and differential re-ingest tests. Owner: Dataset platform. Review by 2027-03-01. |
| TM-19 | CAS tampering/replay | An attacker deletes an object, serves bytes under the wrong digest, swaps a manifest, or replays valid evidence for another job/task/model. | SHA-256 addressing, immutable writes, identity-bound evidence and replay checks; since 445 the bucket and database are the record and a batch job's local tree is a discardable ingest slice. | 2 | 5 | 10 High | **Mitigate**: bucket IAM/versioning/retention, conditional creates, restore drills, bind every receipt to tenant/job/task/model/image. Owner: Storage. Review by 2027-03-01. |
| TM-20 | Image/sandbox escape | A malicious task or harness escapes a container/VM, attacks the daemon, host, adjacent jobs, or cloud metadata/control plane. | Containers locally and separate Batch VMs remotely on GCP; digest-pinned runner is configurable. The batch VPC denies all ingress; since 2026-11-10 the deployment gives each VM a temporary public address for egress (`GE_GCPBATCH__EXTERNAL_IP`), so that deny rule, not the absence of an address, is what keeps a VM unreachable. | 3 | 5 | 15 Critical | **Mitigate**: rootless/least-privilege runtime, no host socket, restricted syscalls/caps, network policy, one workload identity/job, patched base images, escape tests. Owner: Runtime. Review by 2027-03-01. |
| TM-21 | Availability/data loss | Database, CAS, secret store, Temporal, or relay loss makes runs unrecoverable or leaves metadata pointing to absent authority data. | CAS/content identity and durable workflow designs exist. A disposable PostgreSQL 18 copy and snapshot rollback are proven; dedicated Cloud SQL backups/PITR are declared but not deployed or restore-proven. | 3 | 5 | 15 Critical | **Mitigate**: backup/restore objectives and drills, reconciliation, multi-zone production services, fail-closed missing authority data. Owner: Reliability. Review by 2027-03-01. |
| TM-22 | Monitoring blind spot | Secrets leak or jobs fail/spend while logs omit transitions, uploads fail, telemetry is accessed improperly, metrics disagree, or alerts observe only database intent rather than external state. | Structured service logs and several reconciliation paths exist. | 4 | 4 | 16 Critical | **Mitigate**: end-to-end correlation IDs, external-state metrics, secret-safe logs and telemetry, upload-health signals, least-privilege telemetry access, stuck/cost/orphan alerts, synthetic security probes, and independent authoritative audit/reconciliation. Set security targets, each tied to the TM-33 runbook: credential and session revocation propagation time, security alert lag, auth failure and deny rates, and mean time to detect and to contain. None is defined today: the alert policies in `infra/control-plane/dev/` cover CRITICAL and ERROR log lines (identity-sync included), failed jobs, missed run events, uptime, and database memory, lock waits and storage. Owner: Observability. Review by 2027-03-01. |
| TM-23 | Admin misuse/error | An admin bypass, bulk delete, catalog promotion, retry, kill, or credential operation affects the wrong tenant or irreversibly destroys evidence. | Admin role/capabilities and some idempotent deletion semantics exist. | 2 | 5 | 10 High | **Mitigate**: narrow capabilities, scoped previews, step-up auth for destructive actions, recoverable operations, audit, dual control where warranted. Owner: Product/security. Review by 2027-03-01. |
| TM-25 | Tampering / denial of service (live relay) | A compromised agent VM writes its phase prefix: thousands of trial names in the index, oversized or endless batch objects, a huge log tail, or a replay of step 1, and every viewer's trial-stream poll and job-log read makes the shared API fetch it; enough viewers or streams on one hostile job tie up API workers and bucket reads for every tenant. | Implemented per read: per-object caps, at most 64 batches per trial per read, which stops after the batch that crosses 32 MiB (so at most 32 MiB plus one batch, up to 64 MiB), bounded discovery, a read that stops at an unreadable batch, one read never splicing two executions, VM-side scrubbing from the VM's own secret payload, the prefix scoped to the job phase and deleted with its scratch (`packages/ge-core/src/ge_core/live_relay.py`, `packages/ge-core/tests/test_live_relay.py`). Absent: a cap on concurrent relay-backed streams per viewer or job and a per-job bucket read rate. | 3 | 3 | 9 Medium | **Mitigate**: admit relay-backed streams under a per-viewer and per-job concurrency cap and a poll interval the server owns; alert on repeated budget exhaustion for one job. Owner: API. Review by 2027-03-01. |
| TM-26 | Route/credential confusion (phase) | Before STA-101 a fresh run minted one gateway key whose `extra_models` included the judge's alias, and the agent VM held it; an agent that found the key and guessed the alias could call the judge model to help solve the task, inflating a weaker model's score, and the judge's calls landed in the agent's metered cost. The rubric never leaves the grader VM. | Scope: TM-26 covers platform-gateway runs only. Direct own-key Batch runs, such as the sampled RandomBench runs, use the submitter's saved per-phase credentials instead; see [Batch role credential delivery](two-vm-gcp-batch.md#security-invariants-and-scrubber-guarantees) and the phase-scoped credentials row above. Implemented (STA-101): a fresh run that names a gateway judge (self-hosted or CheaperInference) gets two keys. Submission stores the judge key's secret path in `job_gateway_routes.judge_secret_ref` (`judge_key_secret_ref` in `services/api/src/ge_api/services/jobs.py`, also for run and run-group retries); the worker mints the agent key for the agent's model alone (`GatewayRouteRequest` carries one model) and a judge-only key named by the job's judge role (`role_route_id`, `_activate_judge_key` in `services/worker/src/ge_worker/service.py`), saved in `judge_token_id` and passed as `judge_gateway_runtime`, which only the verifier channel receives on every lane (`LocalHarborRunner._credential_channels`; Batch's combined payload stays on the host runner). Release revokes both keys, a pause hand-back drops both tokens, and the orphan sweep keeps the judge secret. The agent key's usage, which ingest books as the trial's agent cost, no longer includes judge calls; ingest stores the judge key's spend apart in `jobs.judge_cost_usd` (`_judge_usage` in `service.py`, `_judge_cost_values` in `results.py`), and the automatic retry's spend ceiling counts it when the platform pays for that judge, never below the judge share its launch budgeted (`job_submissions.judge_estimated_usd`, `run-submission.md`) while the judge has its own key; a judge on the agent's key is in that key's metered spend, and floors at the share when the harness reported the job's cost (`jobs.cost_measurement_source`). A regrade keeps its one judge-only key (445, `_regrade_judge_route`). No key this code mints lists a second model. STA-143 removed the two paths that served routes from before STA-101: an agent key listing the judge, and a verifier left on an agent key an older worker had minted. It did so after a production count on 2026-12-04 found no unfinished route needing either. A shared key an older worker had already minted would not be re-minted. Residuals, shared with a judge credential: a task graded in place runs its verifier, with the judge key, on the agent VM, and a task Compose service that names the judge variable holds it there (the "Phase-scoped credentials" row). Production attestation attempt (STA-144, 2026-12-05): Deploy 47411653177 released main VM commit `74f4a29b71d0a1cc2b8972c3bc343fcd7fbd641e` containing STA-101 and STA-143. Two read-only count queries on fresh distinct-judge routes submitted and started after its completion (2026-12-04 20:03:05Z) returned no rows, both for completed successful jobs and for routes across all statuses. No lane has positive production evidence of the split keys or separate judge metering; the attestation is inconclusive, not a successful live authorization check. Compatibility shield: Implemented and unchanged; live ingest and bounded backfill leave a fresh run with a distinct judge model out of evaluation-configuration digests, while grader-only regrades and same-model routes remain eligible (`evaluation_config.py`, `results.py`, `evaluation_config_backfill.py`). | 1 | 3 | 3 Low | **Mitigate**: attest phase-key isolation in production (a fresh run's agent key is refused on the judge alias while its verifier grades), then let routes with a judge key leave the compatibility shield. Owner: Gateway. Review by 2027-03-01. |
| TM-27 | Information disclosure and host authority (phase separation) | On the GCP lane one trusted runner receives a per-job `SecretPayload` containing both roles; its host also has the runner's shared cloud identity. Deployed IAM, read on 2026-12-15, matches the source: that identity reads the whole Batch bucket, may rewrite anything under `jobs/`, and is the accessor the worker binds to every in-flight job's `ge-job-<uuid>` secret. A process that controls the host can therefore list `jobs/`, take another job's UUID and read that job's live secret (agent and judge credentials, gateway keys, task secrets) while it runs, as well as rewrite its run files (STA-325). A privileged verifier can control that host, so role projection and the bridge metadata rule do not contain that verifier's authority. | Role credential projection remains. The shared Compose policy permits `NET_ADMIN` in task containers and boolean `privileged`, `cgroup: host`, and validated stack limits in dedicated Harbor-resolved verifier definitions, for prebuilt and source-built execution, including step verifiers graded in place. Launches on Docker (including GKE workers) and GCP Batch require reviewer acceptance or a current owner's trust receipt for the exact stored task version to allow `privileged: true` or `cgroup: host` in a separate verifier. Uploads can stage a version for review. The worker applies the rule to queued jobs and at Batch phase starts. Shared/fallback agent definitions retain the agent policy. Environments with any allowlist, no-network, or non-empty `blocked_hosts` baseline or phase refuse `NET_ADMIN`, `NET_RAW`, and `ALL` in Harbor's firewall namespace, including named-network `main` and transitive service joins; they refuse `privileged: true` anywhere in loaded authored Compose because host authority can change the firewall from another namespace. Wholly public environments retain the relaxed permissions, and helpers in their own namespace may retain `NET_ADMIN`. Other host-namespace, device, socket/path, and network restrictions remain, and the bounded SafeLoader rejects Python constructors. These configuration checks do not make a privileged verifier host-isolated. A task's own `[metadata.ge] privileged_environment = true` opens boolean `privileged` or `runtime: sysbox-runc` (that exact string) in its agent environment only, on a wholly public network only, and nothing else; a privileged service controls its VM and the grader on it, so its scores are only as trustworthy as the agent. On Docker, GKE and GCP Batch, `privileged: true` in the agent environment also requires acceptance, curated benchmark status or the author’s own unreviewed lineage at API admission and worker launch. Sysbox alone needs no lineage approval. A Sysbox service maps container root to an unprivileged host user and exposes no host devices (measured 2026-11-10 on one Debian 12 Batch image with Sysbox CE 0.7.1: 16 device nodes against 145, no host disk, `mount` refused, an inner `--privileged` container still 16), so it is the preferred form; that is one measurement, not a proof of isolation. For Harbor and Batch plugin jobs, the worker also sets a Docker workload cgroup before the runner starts. Host OUTPUT drops workload TCP to the IPv4 and IPv6 metadata addresses while keeping DNS. The trusted runner uses a separate slice for its cloud calls (review runners bind no Docker socket and are excluded). Startup fails if the daemon or either rule cannot establish that separation. This is defense in depth against host-namespace workload traffic. A process with full host authority can change host policy. | — | — | Not rated for relaxed policy | **Accepted scope** (principal, 2026-10-28): relax grader permissions and task-owned firewall administration using the existing VM model; a new VM design is not required. A task's privileged agent environment follows the same model (requested by the principal, 2026-11-09): its owner opts in per task, and that task's grade is not tamper-resistant. A launch from a package's own `start.sh` (ADR-0098, 2026-12-24) gives that script the VM's Docker socket, hence the whole VM: only the version's contributor may launch it, with no admin bypass, and its grade is not tamper-resistant either. Cross-job cloud isolation is not established by this permission policy, and the former low rating assumed unprivileged containers. ADR-0036's per-job account closes the cross-job read and write only once the shared account loses its bucket-wide read, its `jobs/` write and its bindings on other jobs' secrets. Owner: Runtime. |
| TM-24 | Dependency/control bypass | A review or local hook is bypassed, tests are scoped incorrectly, generated artifacts drift, or a documented mitigation is not present in the deployed revision. | Pull-request review, impacted-surface checks, OKF validation, dependency policy. | 3 | 4 | 12 High | **Mitigate**: protected required CI on canonical commit, deployment provenance, control tests, exception ledger with expiry. Owner: Engineering. Review by 2027-03-01. |
| TM-28 | Tampering / denial of service (task identity) | A contributor indexes a bundle whose `task.toml` names another user's `org/name`, by `se push` (`POST /bundles`) or a repository import. Canonical dataset publication (`PostgresDatasetPublisher._publish_locked`, built only by the admin-checked CLI and by the dataset worker after its own admin check in `ge_orchestrator/dataset_activities.py`) indexes through the same function and can also supersede a contributor's task; its replacement is benchmark-visible rather than private, so there it is the contributor's own version that leaves the default listing. `index_prepared_bundle` gives it the next version and supersedes the incumbent (the supersede block in `bundles.index_prepared_bundle`) with no owner check, and the default task list hides superseded versions (`routers/tasks.py:221`, `:304`); the new version is private to its author, so the original disappears from listings for everyone else. An import writes a repository's every folder in one request, and a catalog task folder copied without renaming does this by accident. | Implemented: `org_refusal` (`services/orgs.py`, `okf/architectures/task-orgs.md`) runs before `index_prepared_bundle` mints a version, read-only at `POST /uploads` (`open_session`) before files are sent, and before new-task and fork drafts are created or sealed. A non-admin adds a version only as the name's first author or an org member, never over a canonical (`benchmark_reference`) version, and a new name requires an existing org (membership for non-admins; missing orgs are refused for admins too) or the writer's own user-id org (`org == user_id`); forks kept in their parent's org are exempt because they already refuse an occupied name. Org membership is an `org_members` row or a grant, verified in the last 30 days, on the org's linked GitHub installation. An import already running keeps indexing its remaining folders after a demotion, since each folder activity rebuilds the owner as a contributor. | 1 | 4 | 4 Low | **Accept residual**: an org member can version another member's task by design, and an admin can supersede any task; an admin's ordinary `se push` version is not canonical, so its first author may supersede it. A linked GitHub org also admits its outside collaborators as members, since GitHub lists the installation for them; accepted by the principal, and an owner can unlink. Owner: Authoring. Review by 2027-03-01. |
| TM-29 | Denial of service (control worker) | Repository imports: before this fix `repo_import_task` ran on the control queue's worker beside job dispatch, cancellation, admission and housekeeping, sharing the Temporal SDK default of 100 activity slots. A folder activity may run 15 minutes and held a database transaction across its GitHub reads, so about 100 concurrent imports across all users would have delayed dispatch and cancellation for every tenant. | Implemented: the API starts `RepoImportWorkflow` on `import_task_queue` (`ge-repo-imports.<deployment>`, `temporal_control.py`), which only the worker's `imports` scope polls (`ge_worker/main.py`, `_worker`), with its own `max_concurrent_imports` slots (default 100). The control queue handles dispatch, schedules, catalog and Search v2 builds, and imports started before the split. One running import per repository. An import reads up to `FOLDERS_IN_FLIGHT` (8) folders at a time; since 2026-10-29 no folder holds a transaction or row lock across its GitHub reads, blob copies or credential check (three short transactions: read, index, trust; only trust reads the version's small stored manifest and image-policy files under its row lock), so a slow GitHub ties up activity slots, not database locks, and the 100 slots serve about 12 imports at once while the rest wait on the import queue. | 1 | 1 | 1 Low | **Accept residual**: imports compete only with other imports. No per-user cap, by the principal's choice ("why limit? ... we can scale"): raise `GE_WORKER_MAX_CONCURRENT_IMPORTS` as imports grow. Owner: Dave. Renewed narrowly by principal 2026-12-03. Review by 2027-03-01. |
| TM-30 | Information disclosure / elevation (in-app plugin runs) | An in-app plugin (run-analysis) runs on the launcher's own sign-in or API key when it is open to everyone, and on the admin's saved one when it is limited to admins (2026-11-08, `plugin_runs.launch_picks`). The agent CLI runs in a Cloud Run sandbox with internet egress, holding that credential in its HOME, and reads the target's run files (transcripts, logs, grader output). Anyone with a run can plant instructions in it, so a launcher who analyzes someone else's run exposes their own credential, and an admin or dev on an Admins-only plugin exposes the card's. A prompt-injected agent could send the credential to an outside host, spend on it, or rewrite the sign-in it hands back so the vault copy breaks until its owner signs in again. A plugin that declares a `[trigger]` (alert triage, 2026-11-07) is also started by an inbound email with no click, as the admin who saved its settings: the alert's text, which a third party can influence (an advisory's package name, a log line in a Google alert), is the run's input to that same agent. | Implemented: a saved pick takes only the saver's own credential (`plugin_runs.save_settings`, `save_own_pick`), and on Everyone a run spends only its launcher's (`queued_run_refusal` refuses any other); an API key never enters the sandbox, which holds only the run's gateway key serving the CLI's one model, and a run with no gateway is refused (2026-11-07, `plugin_runs.freeze_gateway_route`, `plugin_exec.routed_env`); the sandbox sees no container environment and cannot reach the metadata server (`plugin_exec.sandboxed`, probed 2026-10-11); the run's own credential values and known credential shapes are withheld from error tails and refused in report file names and bytes (`plugin_exec.credential_material`); revoking the credential, or deleting or suspending the launcher or payer, cancels queued and running analyses (`revoke_credential`, `plugin_run_poll`); no run's end launches an analysis (watched groups removed 2026-11-21); the per-run secret is deleted when the run ends; a Grok run gets its session without the refresh token, as a trial does, so a single-use refresh token never enters the sandbox (`credential.agent_secret`). An email-started run starts only for an exact sender address whose DMARC result Gmail records as a pass for that address's own domain (`packages/plugins/alert-triage/src/intake/senders.py`), once per Gmail message id (`analysis_events` is unique on plugin and key, so a redelivered message starts nothing), only while the plugin's launch setting is not off, and as an active admin with a usable credential (`plugin_events.launch_event`, through the same refusals as a click); its report is visible to admins and the admin who launched it (`public_inputs` false). Not implemented: no proxy keeps a sign-in outside the agent (an API key now stays at the gateway), and a handed-back sign-in is checked only by shape (`cli_listing.rotation_of`), not with the provider. Encoded or split output passes the literal checks. | 3 | 4 | 12 High | **Accept for now** (principal, 2026-10-12): the plugin is being proven; on Admins only the credential is the admin's own and admins and devs launch; on Everyone (2026-11-08) each launcher risks only their own. Open items: route model traffic through a proxy so a sign-in never enters the sandbox (done for API keys, 2026-11-07), or validate a handed-back sign-in with the provider before it replaces the vault copy. The acceptance covers runs people start and, since 2026-11-08, runs an authenticated email starts (principal: alert triage's email trigger, where a sender's text reaches the agent with no person in the loop); the admin's launch switch still closes the trigger at once. Alert triage (`okf/architectures/alert-triage.md`) keeps its GitHub App key, Gmail and Slack secrets in the job's own `before` and `after` steps, outside every sandbox (`after` pushes nothing and holds no write token): its triage role holds a one-hour read token for the target repository and a one-hour read token for Cloud Monitoring and Logging, its executor role holds no read token, its executor and fixer roles hold the card's `gh` sign-in in HOME (`repo` scope, no `workflow` scope) to commit, push and work their own pull request (`execute/finish.py`, STA-241), the Deploy workflow's deployer mints a token of `alert-triage-resolver` for the error-group resolution step. The token can read and update Error Reporting group metadata in its project, including status, muting and issue links. The resolver grant belongs to the deployer, outside the plugin sandbox (issue 1881). The actors push their own branches (PR 1773, 2026-11-11): no path guard runs on what they push, since the principal removed `protected_paths`, and GitHub still refuses an edit to `.github/workflows/` because the sign-in has no `workflow` scope. Owner: Dave. Review by 2027-03-01. Renewed by the principal 2026-12-02 with the resolver token and the executor's and fixer's `gh` sign-in in scope (STA-241); owner assigned 2026-12-03. |
| TM-39 | Elevation / disclosure (Trace Studio relay) | Reusing a browser ticket or attaching a stale launcher could expose another session's shell and private traces. A compromised shell could expose launcher credentials or reach the metadata service. | The STA-279 loopback fixture uses a synthetic owner and generation, one-use browser tickets, exact browser Hosts and canonical Origins (HTTP port 80 omitted), and distinct per-run page and relay hostnames under the same loopback site. The host-only dashboard cookie belongs to the relay and is scoped to the session path. The launcher connects by numeric loopback and proxies to a fixed loopback dashboard. Its upgrade requires the canonical numeric Host and an absent Origin. Revocation closes both connections and sockets awaiting their first authentication frame. Failed dashboard requests cannot cross a launcher replacement. The relay checks cookie expiry at dispatch and reports an unconfirmed outcome when a dispatched write loses confirmation. The PTY receives a scratch HOME and an explicit environment. The page requires a separate launch credential and the configured Origin before minting tickets. The relay checks terminal dimensions against the PTY format before forwarding. PTY reads follow transport demand. Transport closure cancels blocked input and joins I/O before child teardown. A partial PTY start reaps the acquired child, and a failed write ends the exchange even when input stops. The fixture signals completion even if private tmux shutdown fails. It raises the shutdown error on its own or adds it as a note to an active launcher error. Exiting after external revocation joins the launcher cleanup, and owner shutdown cancels incomplete requests. The fixture snapshots xterm and dashboard browser assets from trusted installations outside the writable run tree before starting the PTY. Startup rejects selected xterm files and installed TTS package files with multiple hard links. The wrapper uses isolated, standard-library-only Python preflight with site initialization disabled. The macOS profile permits content reads for the selected xterm files and the selected TTS package, with directory access for imports. Both origins forbid form submission. The wrapper accepts only a dedicated cache subdirectory for the runtime. The profile denies hard-link creation, AppleEvents and the named LaunchServices lookups. The PTY uses a temporary directory inside its scratch HOME. | 3 | 5 | 15 Critical | **Mitigate**. Owner Dave. Review the dev boundary, metadata isolation on both lanes, gateway-key placement, platform egress and masked recording lifecycle before production. The separate phase-2 synthetic Cloud Run fixture checks an exact HTTPS origin and one-use ticket before upgrade, plus a distinct trusted-parent launcher bearer. Both disposable listeners use the same signal-driven shutdown path. Its named sandbox is egress-off, non-root and admitted only after credential and connectivity checks; the terminal is byte-echo only and dashboard requests are exact allowlisted synthetic routes. The disposable image build verifies credential-path absence before removing the pinned base root home and sets its final user to 65534:65534. At runtime the fixed sandbox helper requires real/effective/saved UID and GID 65534, supplementary groups empty or containing only its own GID, and actual credential-path absence without following links, closes inherited extra descriptors, and refuses unexpected identity, credentials, inaccessible paths or environment; it never changes runtime identity. A refused isolation proof reports only fixed categories, allowlisted boolean checks, a fixed failing step and symbolic errno if available; identity assertion refusal can also include only the observed numeric UID/GID triplets, supplementary GIDs and expected ID. Cleanup is reported separately and deletion is joined even on cancellation. Acceptance is published only in the atomically finalized receipt file, after the stdout announcement; a failed receipt write cannot report accepted completion. Nonzero probe exits never admit, including those carrying a diagnostic receipt. The host-only experiment controller requires an absolute pinned asset root before provisioning, verifies the exact provider origin while private, ignores ambient proxies for control requests, verifies the effective sandbox job profile before execution, and waits for isolation admission before launching the browser. The seventh hosted test (2026-12-05) observed UID/GID triplets `[0,0,0]`, no supplementary groups, and refused admission despite the fixed image user. Cloud Run [v1 `securityContext.runAsUser`](https://docs.cloud.google.com/run/docs/reference/rest/v1/Container#SecurityContext) is unsupported; [v2 Container](https://docs.cloud.google.com/run/docs/reference/rest/v2/Container) and [sandbox CLI](https://docs.cloud.google.com/run/docs/reference/sandbox-cli) document no run UID/GID setting. The tested hosted lane cannot meet the fixed identity policy; keep the chat and rows-only fallback, unchanged refusal, and no further runs. Teardown verifies the exact pushed digest and per-run resource authority before deleting; an ambiguous named-sandbox creation without a supported ownership inspection is unverified, never deleted by name alone. The fixture does not establish production identity, model broker, Batch or recording safety. |
| TM-40 | Information disclosure / elevation (hosted refinement jobs) | A refinement job runs agent CLIs on a machine outside the app, for a workflow's owner who may not be at the page (STA-1435, [ADR-0092](../adrs/adr-0092-refinement-job-admission.md)). A role on a sign-in holds that person's own sign-in, codex's with its refresh token, while the machine can reach the internet and the agent reads traces and repository files that others may have written. A role on a public CLI proxy holds that proxy's own key and address. A role on a private one holds a signed grant for its one model on the app's relay, and neither the proxy's key nor the network's. A job whose owner saved a team database (STA-1431) also holds that database's password if supplied and, for a private one, the owner's Tailscale key. Where a build serves Linear on the MCP route (STA-2051), an agent can read whatever the owner's Linear account can, not just the round's listed issues, and a planner can write issues and comments in the owner's name. A prompt-injected agent could send that text or the sign-in out, or hand back a file of its own: were that saved as it came, the owner's later runs would use a sign-in the agent chose, on an account that is not theirs. It could also spend on the owner's own provider account, with no money limit, until the job's access ends. Separately, whoever controls the refinement service's Google account can admit a job for any active owner with a linked repository, and through it get that repository's tokens and, with the job account too, that owner's model access. It also names the Batch job whose machine time that owner is charged for (STA-1485). | Implemented, and off until both account settings are set: a job with an agent is admitted only for a workflow whose owner the launch setting under Settings, Plugins lets in, which starts at Admins only (`plugin_off`); an API key never leaves the app, and the role gets a gateway key for its one model (`refinement_access.role_access`); a private proxy's grant works only while the job has not ended and within 16 days of its admission, which the relay checks on every call, and removing the credential ends it; only the job itself, by its own key, is given model access, and only for the roles, CLIs and models it was admitted with; a grok sign-in goes out without its refresh token; access ends at finish and in any case 16 days after admission, gateway keys included; removing the credential ends its gateway keys; an inactive account or a disconnected repository gets nothing new. The database's password and key go to the running job alone, for its own lane or workflow, whether or not it reads a run, and not once the connection or the workflow is gone. The owner is charged for the machine and the times Google Batch gives for the job, not for what the service said (`refinement_ends`), and a Batch id of the app's own launchers, or on another launch's usage line, is refused. Nothing of a returned file is saved: the app renews codex's sign-in with OpenAI itself and saves that answer only for the same account and person, never over one the owner replaced (`oauth_refresh.take_back_codex_auth_json`). For claude-code, grok-build and antigravity-cli nothing is taken back, and an owner whose saved sign-in stopped working signs in again. Open: nothing limits where the machine may connect, so Linear text an agent reads can be sent anywhere; a sign-in sent out works until its owner ends it at the provider; a public proxy's key sent out works until its owner changes it at the proxy, and neither the job's end nor removing the credential in the app ends it; a database password sent out works until its owner changes it, a Tailscale key until it is revoked or expires, and they reach what that login and that key may reach, which the app does not check; there is no money limit on a job; suspending an account or disconnecting the repository does not end a gateway key or a proxy grant already given, which works until the job ends; the service's reach over every owner is on trust, with no approval by the owner; it can name a Batch job in the app's project that is old or not its own, and the owner is charged for that job's time; extra data disks, and more than one VM in a job, are not priced. | 3 | 4 | 12 High | **Accepted in part** (principal, 2026-12-24 and 2026-12-25): a refinement or eval job may hold its owner's own saved sign-in, and the key and address of its owner's own public CLI proxy, on a machine with open internet and no money limit, for those whom the launch setting under Settings, Plugins lets in. Accepted on 2027-01-01: a refinement job may reach its owner's Linear through MCP, within the limits in the record. The records are under [Risk acceptance](#risk-acceptance). **Not accepted yet:** the other open points. Before the two account settings are set in any deployment, the job's machine must keep the database's password and the Tailscale key out of the containers its agents run in (STA-1384). Owner: Dave. Review by 2027-03-01 (or earlier, before either plugin is set to Everyone). |
| TM-41 | Information disclosure (refinement sessions collected for the admins) | While an admin has collecting on, the sessions of every owner's refinement and eval jobs are kept in one place that belongs to nobody ([ADR-0099](../adrs/adr-0099-refinement-sessions-kept-for-the-admins.md)). They can hold parts of the owners' traces and repositories, so one stolen admin session shows parts of many people's work. An agent on a job's machine could also send text of its choice, which an admin or an admin's own agents would later read. | Implemented: only the role `admin` reads it, by its id, not a dev and not someone who lost the role (`_opened` in `services/traces.py`), and only a signed-in browser downloads a run, not an API key; it is in no list of workflows and can't be shared; nothing in it is refined, because the row has no owner, by a check in the database, and each job asks for the owner (`_check_owned` and `named_run` in `services/refinement_jobs.py`); a job can add to its own run alone, names no workflow, lane or run, and can read none of it (`services/refinement_collected.py`); the app masks known shapes of secrets before it stores a batch; each run is deleted with the workflow it is of (`remove_trace_folder`); any admin turns collecting off; owners are told in the guide and on their refinement settings. Open: a secret of no known shape is stored as sent; nobody is asked for consent; off leaves what is there; what the text can make an admin's own agents do, once an admin gives it to them, is as open as in TM-40. | 2 | 4 | 8 Medium | **Accepted** (principal, 2026-12-25): the sessions of everybody's refinement and eval jobs may be collected, and read by the admins, to improve the app. Refining or evaluating what was collected is not part of it, and is not possible. The record is under [Risk acceptance](#risk-acceptance). Owner: Dave. Review by 2027-03-01. |
| TM-31 | Spoofing (account takeover at sign-in) | Credential stuffing, phishing or a reused password reaches a contributor or admin account, then its stored BYOK keys, API keys, private tasks and run spend. | Sign-in is delegated to WorkOS AuthKit, in a build that signs people in; this repository's web has no sign-in since STA-1061 slice 1.13 and answers 503 when OIDC is configured, never the development user. The actor table names credential stuffing, but no row treats it. Implemented: self-service API-key issuance has an hourly rate (`api_keys`) and, since 2026-11-09, no cap on live keys; since 2026-12-04 (STA-100), that build's token check parses signed `auth_time` onto `Principal.authenticated_at` (no `iat` fallback) and `deps.require_fresh_auth` (`FreshAdmin`/`FreshOwner`) refuses destructive admin actions (`POST /admin/runs/purge`, `DELETE /forks/{fork_task_id}/return-runs`, and, in a build that serves them, `PUT /admin/people/{user_id}/role` and `POST /admin/compute-usage/months/{month}/close`, which STA-1061 slices 1.12 and 1.7 took out of this repository) with `403 reauthentication_required` when OIDC `auth_time` is absent, stale past `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS` (default 900 s), or presented as an API key, sending the web client to `/auth/sign-in?...&reauth=1` -> `/auth/start` (`maxAge: 0`). The identity provider's MFA and sign-in limits are documented with that build. Not implemented: no lockout, challenge or per-account and per-IP limit on our routes, and no step-up for credential or API-key operations. | 3 | 4 | 12 High | **Mitigate**: extend step-up (fresh authentication) to credential and API-key operations; per-account and per-IP limits with a stated response on auth-adjacent routes. Owner: Dave. Review by 2027-03-01. |
| TM-32 | Elevation (session outlives revocation) | A revoked WorkOS access token can still be accepted until its `session.revoked` event is committed or the token expires. A user deleted in WorkOS keeps access until `user.deleted` is applied. A session-issued API key remains valid until its own expiration (90 days by default and at most 365), its own revocation, or account deletion or suspension. Running compute and already-issued gateway keys can survive revocation. | In a build that signs people in, the signed webhook and `remote-lane-reconcile`'s `workos_deletions` and `workos_revocations` steps (every 300 s on the VM, plus one full startup pass) catch up both Events API feeds. That build registers the pass and the steps as `identity_startup` and `identity_recovery` on the control queue (STA-1056). This repository has neither since STA-1061 slice 1.15, so a public-only build with OIDC records no deletion or revocation and enforces only those already stored. Its `invitation_expiries` runs an invitation expiry consumer (STA-1057); this repository has no built-in one since STA-1061 slice 1.12. The existing OIDC principal query checks the indexed provider and `sid` against durable revocations, before first sign-in and during bearer reauthentication on the live stream. A fresh session for the same account still works. Session revocations now have a database recording timestamp (STA-359); a restore requires [reapplying current denials and catching up the WorkOS feed before traffic](../runbooks/cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359). This recovery step is documented, not yet exercised. A deletion marks the account's plugin runs and Task QA chats for their next access check. Task QA streams re-read the account and trial streams re-check sharing. Those two checks do not reverify the original session token. The local web helper defaults to an eight-hour cookie (`WORKOS_COOKIE_MAX_AGE=28800`). The pinned AuthKit Next.js 4.6.3 SDK fallback is 400 days if the setting is omitted. Hosted cookie, WorkOS session and WorkOS access-token lifetimes await confirmation on STA-102. | 3 | 4 | 12 High | **Mitigate**: enable the production session revocation subscription, confirm the hosted lifetimes and decide whether to bind API keys to sessions on STA-102. Follow up on closing open streams that do not reverify their token and revoking access for running compute. Owner: Dave. Review: 2027-01-01. |
| TM-33 | Incident response (credential or key compromise) | A platform OpenRouter key, WorkOS key, signer or KMS key, GitHub App key or a user's BYOK credential leaks. Delayed revocation or incomplete evidence can extend access and leave impact uncertain. | The [incident-response runbook](../runbooks/incident-response.md) covers detection, containment for sessions, jobs and credentials, evidence custody, customer notification and recovery. It links the existing component procedures and names gaps. | 3 | 5 | 15 Critical | **Mitigate**: confirm the named lead, backup and monitored contact in the [STA-103 security policy draft](https://linear.app/standard-environments/issue/STA-103/write-the-incident-response-runbook) before publishing `SECURITY.md`. Rehearse a credential incident yearly and implement the incident safe-mode switch separately. Owner: Dave. Review by 2027-03-01. |
| TM-34 | Improper output handling (browser hardening) | An escaping miss in agent- or model-controlled Markdown, logs or filenames (TM-07) becomes script execution in a signed-in session, or the app is framed for clickjacking, because no response-level defence backs up the escaping. | Implemented: a human-review document is fetched as `text/plain` (`human_reviews.review_document`) and shown in an iframe with an empty `sandbox` attribute through `srcDoc` (`human-review-reader.tsx`), and the rendered document carries its own CSP `<meta>` (`human_review_renderer.py`); the route's `Content-Security-Policy` response header does not govern the `srcDoc` document. Not implemented: `web/next.config.ts` and `web/src/proxy.ts` set no CSP, HSTS, `frame-ancestors`, `X-Content-Type-Options` or `Referrer-Policy`. Headers added at the Cloudflare edge in front of the main VM were not checked. Where `GE_WEB_GTM_ID` is set, a public guide loads Google Tag Manager after a visitor's Allow ([ADR-0112](../adrs/adr-0112-analytics-consent-choice.md)), so whoever can publish that container can run script on the app's own origin in that page. On `standardenvs.com`, landing Tag Manager shares an origin with the Worker's authenticated `ge_drafts` sessions. Keep `PUBLIC_GTM_ID` unset until STA-1816 restricts container publishing to the owner, who already administers drafts. The bundled PostHog recorder can read the signed-in page before masking it. [ADR-0114](../adrs/adr-0114-signed-in-analytics.md) lists the permitted routes and masking rules. The API and worker also send four account events to PostHog and Google for someone who chose Allow before signing up; [ADR-0116](../adrs/adr-0116-account-moments.md) lists what each gets. | 2 | 4 | 8 Medium | **Mitigate**: set those headers on every web response, with a nonce-based script policy, and a test that asserts them on a page response. Owner: Dave. Review by 2027-03-01. |
| TM-35 | Admin misuse (single-approver privilege) | One admin, or one stolen admin session, purges runs, bulk-deletes, promotes catalog content or reaches secrets with no second approval and no time-bound emergency path. | Implemented: `run_purge` requires `FreshAdmin` (admin role plus OIDC `auth_time` within `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS`, 900 s default, per TM-31) and an unexpired preview token, which lasts 10 minutes and is consumed once. The token is not bound to the admin who made the preview. `preview_purge` stores admin previews with no owner, so any admin holding the token can execute it, and `run_purges.requested_by` names only the admin who executed (`services/run_purge.py`). Not implemented: second-person approval and break-glass access that is time-bound, approved and logged (TM-23 lists dual control only "where warranted"). | 2 | 5 | 10 High | **Mitigate**: two-person approval for purge, bulk delete and catalog promotion; a break-glass role that expires, needs approval and writes to the TM-13 audit. Owner: Dave. Review by 2027-03-01. |
| TM-36 | Information disclosure (an external plugin's order) | `POST /settings/plugins/{name}/order` hands an external plugin's saved pick to its runner, which is a GitHub Actions job (2026-11-12, `plugin_runs.external_order`). On a sign-in pick the answer holds the login itself (Codex's `auth.json` with its refresh token, Claude Code's token, Antigravity's token file), so it leaves the platform for a GitHub runner on every review. The runner asks with an SE key kept as a repository secret; anyone who can push a branch to that repository can read the secret, and with it fetch the login, call every API key its owner saved through the gateway, and use the API as that admin. Since the two workflows read the order (2026-11-12) the credential also sits on the runner beside a reviewer CLI that reads pull request text: a sign-in pick's login, or on an API-key pick the SE key itself. Codex's commands have no network there; Claude Code's have network and Antigravity has no sandbox of its own, so a misled reviewer on those two could send the credential out. OpenCode and Pi, which only the Open Code Review card offers (2026-12-22), have network and no sandbox either. They take no sign-in, so what one could send out is the SE key or the proxy's client key, as on a Claude Code pick that uses a key. | Implemented: the route takes an admin; the card's credential must be the caller's own (`not_yours`), so no admin fetches another's; only a plugin whose manifest says `external` has an order (`not_external`); on an API-key pick the answer holds the gateway address and no key; Off refuses every order; each order, served or refused, logs the caller, plugin, repository and pull request, and its answer is `Cache-Control: private, no-store`; an SE key cannot make or revoke keys (TM-01) and expires within a year; both workflows run only for branches of this repository, and the code-review poster refuses any text that holds the order's login or the SE key. Not implemented: an SE key limited to one route, a login handed out without its refresh token, or a network block for Claude Code's, Antigravity's, OpenCode's and Pi's commands on the runner. | 2 | 4 | 8 Medium | **Accept**: the principal chose on 2026-11-12 to keep the reviews on GitHub Actions and have them read the card, over running them in the app; before this the same login sat in the repository secret `CODEX_AUTH_JSON_B64`. On the same day the principal accepted the runner exposure for Claude Code and Antigravity because the reviews run in a CI job. On 2026-12-22 the principal accepted the same exposure for OpenCode and Pi on the Open Code Review card, alert text in `bot/` pull requests included. On 2026-11-13 the principal also accepted that alert triage's `bot/` pull requests are reviewed (the `bot/` guard left both workflows), so text that came from an alert can reach the reviewer; on a Claude Code or Antigravity pick the poster's credential check is then the only barrier. That acceptance covers the reviewer reading such text, not running it: for a `bot/` branch both workflows run the default branch's copy of the review tool (PR 1827), since an actor may edit `packages/plugins/code-review/` and its token cannot edit a workflow. Not covered: an actor misled into pushing a branch outside `bot/`, whose pull request runs its own copy as any same-repository branch does. Owner: Dave. Renewed narrowly by principal 2026-12-03. Review by 2027-03-01 (or earlier when either CLI can block its commands' network on a runner). |
| TM-37 | Elevation (pull-request code on a VM in our project) | A GitHub Actions job that asks for `self-hosted` and `review` runs on a Batch VM the API starts (2026-11-15, `services/api/src/ge_api/services/review_runners.py`; `code-review.yml` and `open-code-review.yml` ask for it from 2026-11-16). A pull request from a same-repository branch runs its own copy of a review workflow, so its author's code runs on that VM with the job's secrets, as it did on GitHub's runner (TM-36). What is new is where: code that reached the VM's identity, the host's Docker daemon or the network could act inside the project. The runners' GitHub App key sits in the API's environment and can administer the repository it is installed on, so a leak of `ge-main-control-plane-env` now carries that. A forged delivery could start VMs. | Implemented: the container is bridged, so the VM's `DOCKER-USER` rule drops its TCP to the metadata address and it gets no token; it binds no host path, so it has no Docker socket; its user has an empty capability set, the image has no sudo and `no-new-privileges` is set, so the unconfined `seccomp`, `apparmor` and `systempaths` options add no capability and the job cannot reach root's writable `/proc/sys`; the VM's account holds only `batch.agentReporter`, `logging.logWriter` and read on the image repository, and `test_review_runner_access.py` fails when another Terraform file names it; the VPC denies all ingress; the VM is deleted when its job ends or at 65 minutes; the route answers 401 to a body the App's secret did not sign, starts a runner only for a job GitHub itself reports as still queued, and mints a token for the delivery's repository alone; the App is private and is installed on four of the owner's private repositories (general-environments, and from 2026-11-18 harbor-workspace, deep-alert-triage and teleprompter, each with the owner as its only collaborator on that date). Anyone with push access to any of them can queue many such jobs and so start that many VMs, each ended at 65 minutes; push access is the boundary, as for the repository's secrets (TM-36). The other three run their own copies of the review plugins (`scripts/copy-review-plugins.sh`), and general-environments' Actions access is `none` (set 2026-11-19), so no workflow in another repository can download this repository's code. This holds only while each installed repository's "Run workflows from fork pull requests" setting stays off (off on all four on 2026-11-18); turning it on would let a fork's author, who needs only read access, run steps on these VMs, so the launcher would first need to check the run's head repository. Not implemented: an egress limit on the VM (a hosted runner has none), a kernel boundary between the container and its VM, a replay window on deliveries. | 2 | 4 | 8 Medium | **Mitigate**: the listed controls. Owner: Platform. Both workflows were switched to these runners on 2026-11-16; review this row when the open items under "First run on GitHub" in `review-runners.md` are answered. |
| TM-38 | Elevation (a revoked SE key outlives its revoke) | A revoked SE key (`ge-sk-<prefix>.<secret>`) still works: a call with it reaches models on every API key its owner saved, until its LiteLLM key is revoked. The facade turns the SE key into the LiteLLM key `sk-ge-se-<hash>` and never asks the API whether the SE key still works (`_as_litellm_key`, `services/gateway-runtime/src/ge_gateway_runtime/main.py`). Revoking the SE key leaves an `se_key` ask (the `api_keys` trigger in `services/api/migrations/versions/20261109_one_se_key.py`). The worker's gateway sync answers it with `stop_se_key`, which revokes the LiteLLM key through the gateway management origin (`services/api/src/ge_api/services/se_key_access.py`). While that origin is unreachable, the revoked key is still served. After the origin recovers, the next sync pass revokes the key. A failed pass retries when its backoff ends or `remote-lane-reconcile`'s `wake_gateway_sync_asks` step wakes it, whichever comes first, and that reconcile runs every 5 minutes by default (`services/worker/src/ge_worker/schedules.py`). After a successful revoke, LiteLLM 1.100.4 still serves the key for up to 60 s on any gateway instance whose in-memory key cache holds it. `UserAPIKeyCacheTTLEnum.in_memory_cache_ttl` is 60 in `litellm/proxy/proxy_server.py`, and `infra/litellm/config.yaml` sets no `user_api_key_cache_ttl` to change it. | Implemented: the revoke's ask stays until `stop_se_key` succeeds, so the sync retries it after every failed pass. Not implemented: no check of the SE key itself on a call, at the facade or in the LiteLLM hook. | 2 | 3 | 6 Medium | **Accept**: on 2026-11-17 the principal chose to keep this behaviour (#2086, option 3) over a per-call check from the LiteLLM hook to the API, which would add a round trip to every SE-key call. Scope: the outage window and the 60 s key cache above. Owner: Dave. Renewed narrowly by principal 2026-12-03. Review by 2027-03-01 (or earlier when the per-call check is reconsidered or the gateway sync or LiteLLM's key cache changes). |

**TM-40 refinement logs (STA-1944).** The app rejects API keys and checks workflow
ownership before sending an acting claim for one workflow. A share or admin role
alone grants no access. The refinement service supplies structured phase progress,
redacted failed-phase activity and optional Batch timestamps. The app marks the
successful response `Cache-Control: no-store`. It checks the upstream status and error
code together before using a fixed public refusal message.
For a successful response, it checks the Logs document version and field types
before forwarding the document.
See [ADR-0092](../adrs/adr-0092-refinement-job-admission.md).

### Security follow-ups

**TM-27 — cross-job write and secret read (STA-325).** An opt-in GCP Batch canary
uses one keyless service account per job and grants writes at its
`jobs/<job_id>/` managed folder. The saved account follows the job through
its phases and placement retries. The shared identity described in the
register remains the default and can still read and write canary folders.
Fleet isolation requires live IAM verification, draining shared-account jobs,
and removing any remaining broad grants.
[ADR-0036](../adrs/adr-0036-gcp-batch-job-write-isolation.md)

A [hosted team](two-vm-gcp-batch.md#hosted-team-wire-format) job uses the shared
account too, unless its UUID is in the canary map. Its agent-phase secret holds a
grant for every model seat, plus the judge's when it has one
(`SecretPayload.for_phase`), so one such read can expose more credentials than
a single-agent job's.

[A team that runs as an ordinary task](two-vm-gcp-batch.md#a-team-as-an-ordinary-task)
has the same kind of secret, compressed. Its agents share one container, and the
runner hands all their sign-ins to the one class that starts them there. They run
as the same user, so each agent can read the others' sign-ins. The grading VM reads the same
secret and drops the agents' grants before it starts Harbor.

A two-phase `start.sh` job with saved gateway seats stores the grader payload in a
worker-only secret. After the agent phase finishes, the worker grants the saved runner
identity access to the existing grader secret and retires all versions of the agent
secret before placing the grader. The role keys remain scoped to the job and model.

A privileged task with control of a shared runner also has its CAS read and list
access (`infra/gcpbatch/main.tf`, `runner_cas_reader`). That includes retained
`se traces push` files and manifests under digest keys. The plugin-run account
also has CAS read access. Once the GCS client from #4293 ships, the API writes
new live batches to the [private workflow bucket](gcp-control-plane.md#live-workflow-traces),
outside those CAS grants. The bucket policy gives neither account access.
The API shares its runtime identity with VM workers and the billing job,
so the bucket policy cannot isolate them from one another.

A read-only audit of deployed IAM on 2026-12-15 found:

- No canary has been provisioned: there is no `ge-bj-*` account, no managed
  folder in the Batch bucket and no `geBatchJobObjects` role. The shared runner
  still holds `objectAdmin` on `jobs/`, so any of its VMs can rewrite any job's
  run files. ADR-0036 rollout step 1 records the step-2 canary reserved later
  that day.
- The shared runner also holds unconditional `objectViewer` on the Batch
  bucket, and the worker binds each in-flight job's secret to it. A service
  that controls its VM (a task's `privileged_environment`, or a privileged
  verifier) can list `jobs/`, take another job's UUID and read that job's
  `ge-job-<uuid>` secret while it runs. A canary's secret binds to its own
  account, but that does not protect jobs on the shared account. Whether a new
  self-signup account can run such a task on the Batch lane is not traced end
  to end: sign-up grants the contributor role and a personal organization, and
  the prepaid gate checks only the balance (2026-12-15 research on STA-325).
  No disclosure was reproduced.
- The default compute account holds `roles/editor`, and the bucket's legacy
  `projectEditor` and `projectOwner` bindings give project Editors and Owners
  `legacyObjectOwner`, so that account can also write `jobs/`. Cloud Build in
  `global` and `us-east1` defaults to it, and `us-east1` builds used it as late
  as 2026-11-07, so those builds need their own account before Editor is removed.
- No Terraform on `main` declares the `ge-skill2env-generation` and
  `ge-skill2env-validation` accounts, their project and Batch-bucket bindings,
  or the worker's `secretmanager.admin` under `ge-skill2env-secrets-only`.
  `google_*_iam_member` resources own only their own member, so Deploy's
  drift check cannot see these.

Each removal deletes IAM and waits for the principal's yes.

**TM-14/TM-15 — saved leaderboard group storage; owner: Platform.** The principal
explicitly deferred an account-wide retained-byte quota on 2026-10-15; no such
quota is authorized in this change; see [PR #985's storage discussion](https://github.com/davidbzyk/general-environments/pull/985#discussion_r4288964872).
Group names use the existing 200-character benchmark limit. Settings and leaderboard
responses have no size limit since stored scores L3; reads stay paged and aggregate in SQL.
Aggregate retained group
storage across an account's benchmarks remains globally uncapped; an account-wide
quota remains a deferred follow-up, not an implemented control.

## Degradation policy

When a dependency fails, each operation below either refuses (fails closed) or
continues with bounded impact (fails open). Rows marked Required are not
controls yet.

| Operation | On failure | State |
|---|---|---|
| Authentication and role checks | Fail closed | Implemented: OIDC verification (TM-01); `dev_header` refused unless explicitly enabled for a `local` environment. Bind enforcement remains open (TM-01) |
| Counting a trial's score when an evidence check fails | Fail open since 2026-10-19: the check labels the trial and only `absent` evidence keeps a graded run out of counts | Implemented (`trial_policy.counted_evidence`, the evidence row); the principal's choice to confirm against TM-06 and TM-12 |
| Credential or session revocation vs. a cached allow | Revocation wins | Recorded WorkOS session revocation wins in the OIDC principal query (TM-32). Credential revocation cancels plugin runs (TM-30). |
| Sending an unclassified payload to a model or telemetry provider | Fail closed | Required (TM-11) |
| A sensitive admin or credential action when the audit write fails | Fail closed | Partial: API-key create and revoke add their `api_key_events` row in the key change's own transaction, and a purge commits its `run_purges` row before deleting anything (`api_keys.py`, `services/run_purge.py`). Required for the rest (TM-13): a purge records each job's outcome after its files are gone, and other admin actions write no audit row |
| Live relay views | Fail open: best-effort, no authority | Implemented as best-effort (TM-22, TM-25) |
| Incident safe mode: freeze launches, admin bulk actions and credential changes | Operator switch | Required (TM-33) |

## Required security invariants and tests

The following are release properties. A green build without these behaviors is
not evidence that the threat is controlled.

### Identity and tenant isolation

- Production startup refuses development-header identity on any non-local bind.
- Every resource route has an anonymous denial test and a cross-owner denial
  test; list, detail, stream, attachment, retry, cancel, and admin variants are
  separate surfaces.
- Background work rehydrates the submitter's server-side principal and does not
  trust a role, tenant, or credential ID copied from client input.
- A linked WorkOS account's ordinary authentication checks activity, role, capabilities
  and tombstones from the database after acquiring its shared identity locks. A deletion
  committed while the request waited for a lock denies authorization.
- GE, LiteLLM, development, and production use separate database instances and
  service identities; a runtime identity cannot run schema migrations.

### Credential containment

- Database rows, API responses, logs, traces, exceptions, CAS, Temporal history,
  container metadata, and generated configs contain opaque references only.
- Agent and grader receive disjoint secret sets. A hostile agent fixture scans
  environment, mounts, process metadata, network, CAS handoff, and logs and
  cannot recover judge material.
- Refresh, revoke, and run races have deterministic tests. Revocation deletes
  material and makes all later resolution fail, including already queued work.

### Execution and evidence integrity

- Task, environment image, harness, model route, credential role, agent output,
  verifier image/result, and evidence record are bound to one immutable run and
  trial identity.
- Empty output, connection errors, missing judge evidence, invalid digests, and
  unreadable artifacts cannot become `scored`, `succeeded`, or a green lineage.
- Sparse dataset publication binds carried objects to verified inventories and authenticated current references. It checks the presence and size of the complete inventory, then establishes SHA-256 integrity for every carried digest, including bodies semantic validation never opens. A GCS proof is keyed by CAS namespace, digest and immutable live generation, with verified size. Only a complete conditional read can establish the proof. A generation change prevents that attempt from committing. Local storage verifies every carried digest and rechecks file identity, size and change times across the read pass. This check trusts GCS immutability within a generation and the Postgres principals that can write proof rows. The application setting defaults to off, and beast's dataset worker deployment turns it on (`infra/beast/env.example`). With it on, every carried digest is SHA-256 verified before publication: on GCS once per storage generation.
- Registered streaming imports also verify new objects and the envelope header.
  A generation change during verification permits a retry. A stable size or
  digest mismatch refuses publication. The final update requires the same
  manifest and requesting principal and rejects a cancelled or finished run.
  Recovery rechecks administrator access and matches the receipt to that
  principal, manifest and dataset ID. Diagnostics exclude provider messages.
- Agent-produced artifacts cross into a fresh grader only through the declared,
  bounded, digest-verified allowlist.
- Repository-declared preference artifacts remain untrusted retained evidence. The
  host renderer sanitizes HTML into a passive sandboxed `srcdoc`; author scripts,
  navigation and remote loads are removed. A review document exposes nothing the
  reader cannot download from the trial routes, and every read rechecks group and
  covered-trial access, including benchmark-member removal and purge.

### Network and provider safety

- All user-influenced outbound targets share one SSRF-resistant connection
  policy. Tests cover loopback, RFC1918, link-local/cloud metadata, IPv6 local
  ranges, mixed DNS answers, rebinding, redirects, userinfo, proxy variables,
  and post-validation address changes.
- Every model call has a tenant, purpose, exact upstream model/route, credential
  owner and role, timeout, retry budget, token/cost ceiling, and retained usage
  receipt.
- Model/provider responses are schema-checked and rendered/processed as
  untrusted data.

### Supply chain and operations

- Direct dependencies and package managers remain exactly pinned; new package
  releases observe the automated 7-day cooldown unless a fixed exception
  names the advisory it fixes and meets the Dependencies rule in `CLAUDE.md`.
- Executed actions, CLIs, converters, harnesses, and images are immutable by
  commit or digest. Release artifacts carry verifiable source/build provenance.
- The local Docker lane pulls a non-central image (an approved
  `source_images` target, or a `docker_image` the task author pinned) only by
  its digest, without the worker's registry token, and refuses it unless the
  pulled image carries that exact repository@digest
  (`local_image_staging._verify_pulled`, 2026-10-02; a tag beside the digest is
  ignored, as Docker ignores it, 2026-10-28). The check proves
  identity, not trust: a pinned `docker_image` from any host is admitted, as
  the GCP Batch lane already did.
- The registry token, the worker's or the Batch VM's cloud-platform credential,
  goes only to a host that is exactly `<location>-docker.pkg.dev`: no port,
  userinfo, query, fragment or extra label (`registry._bearer`, STA-984). A pulled
  reference can come from a task, and a suffix match alone would accept a string
  such as `attacker.example?x=-docker.pkg.dev`, whose request host is
  `attacker.example`.
- Batch VM target discovery and build-evidence readers isolate host evidence from
  untrusted task and agent files (`local_runner.compose_interpolation_env`,
  `gcp_batch/runner._host_owned_trial_files`, `_read_host_owned_evidence_text`,
  `image_digests`, `_source_build_pull_plan`, STA-986). Compose interpolation uses
  Harbor's Docker-client allowlist, non-credential selectors, limits, and `"1"`/`""`
  presence flags for `environment` secrets and the judge service slice, excluding
  ambient host variables and agent credentials (including `API_PROXY` per-agent
  keys). Evidence discovery reads host-UID regular files (`task.toml`, executed
  `docker-compose.yaml`, `lock.json`, and `image-build-*.jsonl`) via `O_NOFOLLOW`
  on every traversed directory and leaf within `MAX_INGEST_JSON_BYTES`, rejecting
  symlinks, foreign UIDs, sibling run directories (passing `job_id` in `run_phase`),
  and nested agent-writable directories such as `agent/`.
- On the local Docker lane every job shares one daemon, so an image alias is a
  mutable tag another job can move between staging and Harbor's build. A job that
  froze aliases runs `PinnedDockerEnvironment` (2026-10-03): from the model
  Compose itself resolves, an overlay gives every building service
  `additional_contexts` naming each alias's frozen `repository@digest`; a
  prebuilt `docker_image` alias, any non-building service whose image is an
  alias, and any `type: image` mount of an alias use that digest; a start whose
  model cannot be read fails; and staging keeps an image only when the daemon
  holds that exact reference. Not pinned: a tag another service of the same
  project builds is still read from the daemon, as the job's own build output.
  Images in executed Compose files with `!reset`/`!override` now enter inventory
  through the shared bounded, reset-resolved parser, so their collected aliases
  can be frozen and pinned by the existing mechanism.
  A repository digest alias and its mapped target must each carry a valid digest
  before either runner stages or overlays it. They may differ (2026-10-30), because a
  multi-arch pin's registry copy reads as its amd64 manifest, so a registry row is
  trusted to name the same image. Publication checks the same validity on existing
  mappings and inspected manifests before recording them, and never builds or pushes
  under a digest alias. A pin with no row is pulled from its own registry at runtime.
  Bare image IDs are not repository manifest digests.
- Image dependency analysis charges tokens, edges and projected substitutions before
  retaining results, with per-task work, reference-count and byte limits shared by
  ordinary and on-demand inspection. Docker and GCP admission also bound aggregate
  work and reference storage; GCP drains each batch of at most 16 inspections before
  retaining more. Exhaustion refuses the whole submission rather than truncating it.
  Docker's group candidate budget is checked before registry mapping or publication;
  compact facts release task views after inspection. Partial mapped image results
  count toward retained-reference storage before any publisher starts.
  Both lanes use one candidate-byte ledger in `sandbox_image_admission`. Key-only
  Compose arguments without usable defaults refuse selected dependencies; earlier
  ARG defaults resolve lazily under the same bounds without controller values.
- Automatic dataset publication inspects or exports build-host images only with
  one active catalog association matching the planned directory, rechecked at
  apply. The association requires an admin-published canonical dataset with pinned
  task membership; name matches alone grant no host authority. Task-org lookups
  require membership in that org, while slash-qualified catalog ids require an
  exact published catalog. Before import, both lanes and the CLI remain registry-only
  even under force. This establishes the catalog association, not per-reference
  provenance or approval of the current revision. Explicit operator image pushes
  are separate from task-triggered publication.
- Cancellation and timeout reconcile against the real provider state and clean
  reservations, secrets, VMs, jobs, and temporary artifacts. An orphan sweep is
  independently runnable.
- Restore, credential-rotation, provider-outage, compromised-image, and leaked-
  artifact exercises are run and recorded.

## Abuse cases for security review

Reviewers should actively trace at least these stories through changed code:

1. A contributor changes a UUID in a request or stream URL to one owned by a
   different user.
2. A benchmark includes a symlink, decompression bomb, hostile filename,
   prompt injection, MCP server, and network callback.
3. An agent obtains root inside its own container and searches for judge keys,
   hidden tests, host sockets, metadata credentials, and adjacent work.
4. A model returns HTML, terminal control bytes, a shell fragment, an internal
   URL, a fake success object, and a secret-shaped value.
5. DNS resolves publicly during validation and privately during connection.
6. Refresh, revoke, cancel, retry, and completion occur concurrently on the
   same credential or run.
7. The agent finishes while the provider says the VM failed; the grader emits a
   partial file; the UI must show the authoritative, non-scored failure.
8. A dependency or container tag changes upstream without a repository diff.
9. A user requests 500 tasks, multiple harness/model targets, pass@N rounds,
   and retries against the most expensive available route.
10. A worker dies after allocating a cloud resource or secret but before
    persisting the external reference.
11. An agent VM pushes a live prefix with 7,000 trial names, a 1 GiB batch
    object, a step-1 replay after step 400, and a log tail that never ends, while
    fifty viewers stream it; each API read must finish inside one budget and
    other tenants' requests must not wait.
12. An agent finds its gateway key on the VM and calls the judge's alias with
    the task in hand.

## Risk acceptance

A risk may be accepted only when the record names the exact scope, rationale,
compensating controls, owner, approver, and expiry/review date. Acceptance never
changes an unimplemented control into an implemented one. Expired acceptances
fail review until renewed or closed.

The development-header identity acceptance record is: scope — loopback-only
local development; rationale — permit development before production identity
is configured; compensating controls — local bind by deployment discipline,
the `Settings.dev_header_is_local_only` validator that requires an explicitly
configured `local` environment, and the header's removal from the browser bridge
(403); owner — Identity; approver — repository principal; expiry — October 17,
2026 (renewed at the 2026-09-19 review from its lapsed September 17 date by
the principal's merge of that review, shortened from 90 days because the
loopback guard TM-01 now requires is not yet in place). It is not accepted for
a LAN-exposed, preview, staging, production, or other shared deployment.
As of 2026-11-05 this acceptance has lapsed: its October 17, 2026 expiry
passed. STA-105 closes the unset-label gap. Loopback bind enforcement remains
open. The historical acceptance stays lapsed pending the principal's decision.
The previous sentence continues the historical record: it fails review until
the principal renews or closes it.

The in-app plugin run acceptance record (TM-30) is: scope — run-analysis and any
later in-app plugin run, on the launcher's own credential when open to everyone
and on an admin's when limited to admins, plus the `alert-triage-resolver` token, the
card's `gh` sign-in held in HOME by the alert-triage executor and fixer as their
review rounds need (`execute/finish.py`, STA-241, PR 3268), and, in the alert-triage
eval's trials, the same pattern with a token the world mints for its fake GitHub
(`world.py`), so no real credential is exposed there; rationale — the real agent and its eval both need it,
and nothing gets around it (principal, 2026-12-02); compensating controls — those TM-30 lists as implemented, and the
admin's launch switch (off or admins only) closes it at once, and for an event trigger closes the intake too; owner — Dave;
approver — repository principal (2026-10-12, extended to email-started runs 2026-11-08, renewed 2026-12-02, owner assigned 2026-12-03); expiry — March 1, 2027 (TM-30's review date).
The 2026-12-02 renewal closed the lapse recorded on 2026-11-14: the expiry had
passed, and the `alert-triage-resolver` token was outside the scope.

The hosted refinement job acceptance record (TM-40) is: scope — a refinement or eval job
that holds its owner's own saved sign-in, or the key and address of its owner's own public
CLI proxy, on a machine with open internet and no money
limit, for a workflow whose owner the launch setting lets in; rationale — that person's own
agents do the work, each person risks only their own sign-in or key, and a public proxy's key
is no different from a public API key; compensating controls —
those TM-40 lists as implemented, and the launch setting of the two plugins
`workflow-refinement` and `eval-creator` under Settings, Plugins, which every job with an
agent is checked against when it is admitted (`refinement_jobs._admission`); approver —
repository principal (2026-12-24 for the sign-in, 2026-12-25 for the proxy); owner — Dave;
review — by 2027-03-01, and before either plugin is set to Everyone. Both plugins start at Admins only: the app's admins and
devs, each on their own sign-in. At Everyone each person uses their own by their own
choice. Off stops new jobs and lets a running one go on to its end. Not covered: the
team database's password, the Tailscale key, and the service's reach over every owner.

The Linear MCP acceptance record (TM-40, STA-2048) is: scope — a hosted planner or builder
reads everything its owner's Linear account can, on a machine with open internet, and a
planner also calls `CreateIssue`, `UpdateIssue` and `PostComment`; rationale — parity with
local refinement agents, which already use their owner's Linear tools; conditions — a
builder only reads, tools that merge or run automations are blocked, the setting starts at
Off, and eval jobs get no live Linear; controls in this repository — the job check
`live_refinement_job` refuses ended jobs and eval jobs; approver — repository principal (2027-01-01); owner — Dave;
review — with the record above, by 2027-03-01. The tool limits and the setting are not in this
repository: a build that serves the route has to enforce them first.

The collected refinement sessions acceptance record (TM-41) is: scope — collecting the
sessions of everybody's refinement and eval jobs, and the role `admin` reading and
downloading them; rationale — the sessions are the data that refinement is improved with,
which is standard practice; compensating controls — those TM-41 lists as implemented, and
the switch under Settings → Plugins → Workflow refinement, which starts off; approver — repository
principal (2026-12-25); owner — Dave; review — by 2027-03-01. Not covered: refining or
evaluating what was collected.

### Source review (2026-12-01)

The engineering review checked source controls and kept their existing owners, ratings
and mitigation work open. The review dates for those rows run to 2027-03-01.
Production settings and live acceptance require their own evidence.

On 2026-12-03 the principal renewed TM-29, TM-36 and TM-38 narrowly to
2027-03-01 with owner Dave, assigned owner Dave to TM-30 (renewed 2026-12-02,
expiry unchanged), and assigned owner Dave and review dates 2027-03-01 to
TM-31 and TM-33–35, keeping TM-32's 2027-01-01. TM-01 and TM-27 remain pending
on their controls on [STA-105](https://linear.app/standard-environments/issue/STA-105/threat-model-renew-lapsed-acceptances-and-past-due-review-dates).

## Maintenance and review triggers

The Platform/Security owner reviews this model at least every 90 days and after
any security incident. Update it in the same change when any of these occur:

- authentication, authorization, role, capability, tenancy, or sharing changes;
- new credential type, OAuth flow, refresh behavior, provider, gateway, relay,
  self-hosted endpoint, harness, tool, or model protocol;
- new task source, converter, app/MCP surface, archive format, artifact, evidence
  type, score state, or publication path;
- new execution lane, region, cloud service, queue/workflow, sandbox, image,
  network path, storage backend, database, or external callback;
- changes to fan-out, retries, cancellation, budgets, retention, logging,
  redaction, dependency policy, build/release, or incident response;
- a new way a plugin run starts without a click (a trigger's source, its sender
  or event pin, or what the intake hands the agent);
- a mitigation changes state between Required, Documented, Implemented,
  Accepted, or Removed.

Each review must answer:

1. Does the diagram still match deployed data flows and trust boundaries?
2. Are all assets, actors, entry points, and privileged operations represented?
3. Did the change invalidate an assumption or create a new abuse path?
4. Is every threat's treatment state supported by current code, configuration,
   tests, and deployment evidence?
5. Are open Critical/High risks owned, current, and visible in delivery work?

## Primary references

- [OWASP Threat Modeling Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Threat_Modeling_Cheat_Sheet.html)
- [NIST SP 800-154, Guide to Data-Centric System Threat Modeling](https://csrc.nist.gov/pubs/sp/800/154/ipd)
- [Microsoft STRIDE threat categories](https://learn.microsoft.com/en-us/azure/security/develop/threat-modeling-tool-threats)
- [OWASP Top 10 for LLM and Generative AI](https://genai.owasp.org/initiatives/top-10-for-llm-and-genai/)
- [NIST AI 600-1, Generative AI Profile](https://doi.org/10.6028/NIST.AI.600-1)
- [MITRE ATLAS](https://atlas.mitre.org/)
- [SLSA specification 1.2](https://slsa.dev/spec/v1.2/)
- [NIST SP 800-218, Secure Software Development Framework](https://csrc.nist.gov/pubs/sp/800/218/final)
- [LifeOS ThreatModel skill](https://github.com/danielmiessler/LifeOS/blob/main/LifeOS/install/skills/ThreatModel/SKILL.md)
- [LifeOS security policy and model](https://github.com/danielmiessler/LifeOS/security)
- [LifeOS project overview](https://ourlifeos.ai/)

## Harness version strings (2026-09-23)

A picked harness CLI release reaches Harbor installers that splice it into shell commands unquoted (13 of the 15 installers that honor a version). For an unknown pick the API fetches only after the harness row admits its shape, and an explicit catalog refresh is admin-only. The API admits only releases present in the synced catalog, and the runner re-checks each against its release row's anchored shape and the character set `[A-Za-z0-9._+-]` before Harbor sees it; a row whose shape matches a shell probe is refused at construction. See [Harness release catalog](harness-release-catalog.md).

## Hosting and open sign-up surfaces (2026-09-25)

Open sign-up is decided in [ADR-0051](../adrs/adr-0051-open-self-signup.md). New accounts are contributors and use their own model credentials. How sign-up is limited and watched is documented with the build that signs people in since 2026-12-24 (STA-1062).

- **Anonymous reads (closed at the site, 2026-09-30).** The API still answers a request with no credential for the dataset list, facets, detail and leaderboard and runs of completed, graded benchmark tasks, and an invalid credential is 401. The web bridge, the only internet path to the API (the tunnel reaches port 3000 alone), now answers every call without a session 401 and forwards nothing.
- **Dev role.** A dev has admin reach but not `is_owner`, so it cannot spend the owner's keys (the gateway's `platform` route) outside `local`, invite, or change roles.
- **WorkOS webhook (2026-11-07; STA-577).** This repository serves none: the web relay went in STA-1061 slice 1.13 and the API route in slice 1.15. A build that signs people in serves one with no session, checked by WorkOS's signature, and documents what a leaked signing secret could reach (`workos-identity-lifecycle.md`).
- **Stripe Checkout (STA-937).** This repository has no Stripe relay or proxy exemption since STA-1061 slice 1.1 and no Checkout, confirmation or webhook route since slice 1.5, so a build of it alone receives no Stripe delivery. A build that takes payments supplies them and documents their checks ([ADR-0045](../adrs/adr-0045-stripe-prepaid-checkout.md)).
- **Shared organizations (2026-12-07, STA-65).** Since STA-1061 slice 1.12 this repository has no route that creates an organization, sends or answers an invitation, or changes a member. A build that has them documents who may use each and what an invitation can give away. What a member can then read is enforced here: joining opens the organization's private tasks, benchmarks and runs at once, a removal closes them at the next request, and a fork the person made stays theirs ([ADR-0014](../adrs/adr-0014-private-means-organization.md), [Billing organizations](organizations.md)). Zero sends an account the organizations it is in and their members by name. The `internal` organization goes to an admin or dev alone, and nobody is sent its members. No code here reads or writes an organization's invitations.
- **Charges (2026-12-08, STA-65).** No code here fills or reads the charge tables. Zero sends whole rows, so a table that a build publishes to show charges must hold no cost, markup, price per second, machine or region ([ADR-0020](../adrs/adr-0020-accounts-see-charges-not-cost.md)).
- **Slack button presses (2026-11-10).** `POST /api/slack/interactions` also answers without a session: `web/src/app/api/slack/interactions/route.ts` is outside the matcher, refuses a body over 256 KiB, and forwards the raw bytes with `X-Slack-Signature` and `X-Slack-Request-Timestamp` to the API's `/plugin-events/slack`. The API answers 404 while `GE_API_SLACK_SIGNING_SECRET` is unset and 401 to a signature that does not cover the body or is older than five minutes. It acts only for Slack user ids the plugin's `[slack] allowed_users` names. It answers only at a `response_url` on `https://hooks.slack.com/`. A leaked signing secret lets someone press a button as an allowed user: close an alert or start one more run of it.
- **Review runners webhook (2026-11-15).** `POST /api/github/review-runners` is the third route that answers without a session: `web/src/app/api/github/review-runners/route.ts` is outside the matcher, refuses a body over 256 KiB, and forwards the raw bytes with `X-Hub-Signature-256`, `X-GitHub-Event` and `X-GitHub-Delivery` to the API's `/github/review-runners`. The API answers 404 while any `GE_API_REVIEW_RUNNERS_*` setting is unset and 401 to a body the App's webhook secret did not sign. A signed `queued` delivery for a job carrying `self-hosted` and `review` starts one Batch VM, and only while GitHub reports that job as waiting; a signed `completed` one deletes that VM (TM-37, `review-runners.md`). It has no timestamp window or IP allowlist.
- **Gateway relays (2026-12-17).** `POST /api/internal/gateway/saved-keys` and `/api/internal/gateway/record-switch` answer without a session: both are outside the matcher and forward the body and `x-ge-gateway-token` alone (`relayGatewayAsk`, `web/src/lib/gateway-relay.ts`) to the API's `/internal/gateway/...`, which answers 401 unless that token equals a set `GE_METER__GATEWAY_HOOK_TOKEN`. The answer is a status with no body. Record-switch writes the named person's call-record switch to the gateway as their `users` row holds it.
- **Plugin sign-in redirect (2026-11-10).** The web proxy refuses every API redirect except rows of `PASSED_REDIRECTS` (`web/src/lib/api-transport.ts`): a pinned GitHub archive, and `plugin-events/<plugin>/sign-in` or `.../sign-in/<name>` (never `.../callback`) to `https://accounts.google.com/o/oauth2/v2/auth?...` or `https://github.com/login/oauth/authorize?...` only (GitHub's added 2026-11-11 for the card's Sign in to GitHub). The sign-in routes are admin-only, and the callback spends a one-time state row tied to the admin who started it (ten minutes). The refresh token it stores goes to Secret Manager and is never returned.
- **Hosted VM.** Only 80 and 443 are public; SSH is IAP with OS Login; friends' keys sit in the KMS-backed vault bucket (`GE_SECRETS__BACKEND=kms` in the VM's environment template, `infra/main-vm/env.example`); the file vault is local-only.

- **Public Benchmarks page (2026-11-06).** A signed-out Zero socket on `zero-dev.standardenvs.com` reads the listed benchmarks' stored documents and nothing else; a card shows the owner's display name to anyone, and an admin's listing is what puts it there. The documents are built ahead of time as a contributor with no grant, through closed Pydantic models, so a visitor reaches no API route, no application table and no private field, and the page writes every value as text. The graded history includes visible team trials without public scoring proof as individual rows. The leaderboard and grouped totals require that proof for teams. The page publishes grades, tokens and cost (a leaderboard row's tokens per round split into input, cached and output since 2026-11-14); another account's ordinary run is included with no name. That publishes usage the Confidential row otherwise keeps owner-scoped, and the principal chose it: the page shows what any signed-in account already sees on a published benchmark. The `analysis` part (2026-11-13) adds only task counts per domain and capability, mean rewards over domain-and-capability pairs of five or more tasks and over every domain and capability, a thin one under five marked `thin` (2026-11-15), and registry wording, computed from the stranger's own leaderboard pool and the labels of each member's pinned version (`analyze_stats.public_sectors`), never from the owner's stored board, so it counts no owner-only or draft-revision run, reads no label of a version a stranger cannot see, and names no task, run or account. The `measures` part (2026-11-15) adds per row the board's aggregates the app's Ranked, Per round, Reward against cost and wall time cards draw (token kinds, thinking share, cache hit rate, cost, wall time and reward, each with its task count and median, and one-round usage sums; no interval or quartile, since the page draws bars only), over the same stranger pool (`analyze_stats.public_measures`), with the same exclusions. It is the one public part that reads the owner's stored board: `_stored_measures` copies the setup board's rows only when that board has no mark and counts, row by row, exactly the trials the stranger's leaderboard rows count, and drops every row the stranger has not; otherwise it reads the stranger's pool keyed. Equal trial sets are what keep an owner-only, draft-revision or private-version trial out of a copied figure. The `bytask:<key>` parts (2026-11-15) add, from the same read, each member task's mean of that measure per row with its trial count, named by the task's org and name, which the `tasks` and `runs` parts already publish. No internal identifier leaves on it: its `group` key is `c` and a shortest unique prefix, eight or more hex characters, of a sha256 of the saved model group's id or the configuration digest (`analyze_cells.public_keys`, the one function public parts take a row key from), never a prefix of either. A signed-out request naming any private query is 401 with no call to Python. A hand-written query is refused by zero-cache, and the empty permission rule returns no rows if that refusal is ever turned off. `scripts/zero_public_load.mjs tables` checks the refusal on the default configuration and the rule with `ZERO_ALLOW_LEGACY_QUERIES=true`; rerun it both ways on every Zero pin move. Nothing limits how many signed-out sockets one address opens, so a flood reaches the same zero-cache the app reads, and each `runs` chunk a socket names is a query with no upper bound; a cap on the chunk would not help, since another socket gets past it, so the control would be a rate limit at the edge. The 50-visitor run on production decides whether that needs more.

App pages and private bridge calls, including `/docs`, `/openapi.json` and `/health/ready`, require a WorkOS session. Each signed provider relay uses the exact route and API signature checks described above.


## Runner preparation (2026-10-01)

Catalog workers store retained receipts on the dataset queue and reject private signing configuration; runner builds use a separate queue, fresh managed VM and Docker daemon, and dedicated build identity. API receipt queries verify signatures against external public trust. Provider-adapter adoption, evaluation-worker phase holds and launch readiness consume these verified receipts. See [runner builder setup](../../infra/beast/runner-publications.md).

OCI labels establish compatibility; they do not authenticate a publisher. Automatic replacement adoption requires a signed v2 `RunnerImagePublication` receipt. Its Ed25519 signature binds the immutable digest, provider, configured repository, contract, committed source revision and public key fingerprint. The API and worker verify against a public PEM outside Temporal. Legacy strings, unsigned v1 results, altered receipts and signatures from another authority cannot authorize adoption, including through a completed build workflow result.

The builder authorizes destinations from its trusted deployment configuration before registry inspection. GCP uses its configured runner repository; the retired AWS lane cannot request publication. The activity also checks that its actual workflow ID matches the request-derived provider, repository, contract and authority identity. A namespace client cannot redirect a runner build to another repository or workflow. Source execution requires the build worker's deployed revision or an ancestor of `main` fetched from its trusted repository origin into writable build scratch. Unmerged or unknown caller revisions are refused before checkout or source execution; a verified existing publication remains reusable across code revisions.

Production installs the trusted signing controller on the existing `ge-dev-temporal`
VM, apart from catalog Docker and API/evaluation workers. It holds the private
PEM, mode 0600, and serves only the runner-image queue. It submits authorized source to a fresh managed Cloud Build worker, independently verifies the service-owned pushed digest, then signs locally. The catalog worker stores signed receipts but cannot load signing configuration; its image registry is outside the configured runner write scope. The build account has no signing key or controller credentials. Boot retrieves the two signer halves from existing Secret Manager containers
using explicit numeric secret versions and the restricted controller account
impersonated from VM metadata. Rotation coordinates matching main and signer
halves before admission resumes; independent `latest` fetches are not used by the signer.
No laptop OAuth file or Mac process supplies production credentials.
The existing nft output hook blocks the Temporal/UI `temporal` user from metadata
TCP, except DNS on port 53, for IPv4 and IPv6. Their units prohibit privilege gain.
Cloud SQL proxy runs as a separate `ge-cloud-sql-proxy` user so its metadata refresh
continues. Root, the proxy user and the signer user can still mint controller
tokens and reach signing trust; a compromise of any of them defeats this boundary.
Reviewed main and its dependency installers are trusted
host deployment code running as root; a compromised merged installer can reach
Temporal and signer trust. Caller-selected runner source never runs there. Verify
managed-worker isolation and restricted registry IAM separately; file ownership
alone does not isolate the shared VM metadata identity. See [existing-host setup](../../infra/runner-builder/README.md).

A namespace client can write workflow data but cannot forge the builder signature. The publication workflow stays running beyond completed-history retention; both workflow identities include the verification key fingerprint, so key rotation selects new workflows. The receipt authenticates build provenance rather than signing the OCI image itself. Compromise of the trusted controller or its private key remains outside that guarantee. See [key setup and rotation](../../infra/beast/runner-publications.md).

The opt-in local publisher connection uses a trusted developer/operator's
intentional production administration authority. Hosted Temporal requires a
CA-signed client certificate but has no per-client authorization; queue names
and namespaces do not limit that certificate to runner builds. Compromise of the
local API/worker or theft of its client key grants production workflow control.
This operator development setup retains that authority and is not a restricted
contributor credential. Production publication remains independent of the Mac.


Caught pre-submission failures atomically fence their unsubmitted intent before releasing the global active slot. Failed preparations keep their rolling count and reserved-runtime charges; a lost cleanup acknowledgement is recoverable only from the unchanged preparation-failed marker and ledger generation. A definitive create rejection uses the same owned-generation fence and keeps its rolling charge. Timeout, rate-limit and transport failures retain the slot; a later controller may recover a lost acknowledgement only by finding one exact build and verifying its terminal status against unchanged intent and ledger generations. Global-slot contention remains retryable and adds no rolling charge; exhausted rolling allowance remains permanent.

Managed builds verify exact hash-locked Hatchling (including editable-build dependencies) and both private-fork uv_build backend artifacts when baking the immutable toolchain. Frozen setup and wheel builds disable backend index resolution and use that wheelhouse. Runtime dependencies still download from hash-locked artifact URLs; `--no-index` does not make managed workers offline. Root `uv.toml`, tracked `.venv` directories or symlinks, and `sitecustomize`/`usercustomize` modules in repository import roots refuse before Cloud Build configuration and during recipe evaluation. Managed uv uses a fresh environment outside selected source and the trusted toolchain interpreter with downloads disabled. The shared recipe binds that path and interpreter policy; tracked `.python-version` cannot change the managed interpreter. A controller’s untracked local `.venv` stays outside the recipe. The selected Dockerfile determines every private Artifact Registry base host, retaining explicit ports as Docker auth keys; the bootstrap authenticates those hosts and the destination together. Daily runtime allowance must admit at least one configured build timeout. Root checks passed 145 builder regressions; executable offline checks also passed with uv 0.11.32, the version pinned at the time. This verifies source and offline execution, not a published Linux toolchain or deployed IAM.

## Runner contract foundation (2026-10-02)

Unavailable source or locked-requirements metadata holds an unlaunched job within
the existing 45-minute preparation budget. Successful requirements exports are
cached; failed exports remain retryable. A missing contract cannot authorize
image adoption or a build request.
Git source-command failures use that same hold; no failed lookup supplies a
source revision or permits a build.

The recipe ingredient covers runner Docker instructions, provider entrypoints, parser directives, the build script's static local Python import closure, and ge-core/workspace-dependency backend configuration and custom hooks. Managed probe/build steps synchronize only ge-core without dev dependencies; unsupported backend paths, dynamic metadata/loaders, backend environment overrides, root `uv.toml`, tracked project environments and implicit Python startup modules refuse. Python AST normalization excludes ordinary comments, leading docstrings and formatting; unimported job source and catalog-only Dockerfile instructions do not change the epoch. A signed receipt from a changed executable epoch fails adoption after clean-source revert. The worker and image contract formulas include this ingredient when automatic preparation is enabled; a legacy runner is replaced through the publication workflow rather than a manual rebuild. Hosted workers read the baked descriptor and reject an invalid or missing contract.

The registry resolver keeps no tag or config cache (2026-11-21): every tag lookup and label read goes to the registry, so no earlier probe or concurrent lookup can supply a stale digest or stale labels. A prepared launch uses the digest stored on `preparation_builds` and makes no registry call (2026-11-30).

Catalog registry isolation follows Artifact Registry repository IAM boundaries (`host/project/repository`), including when runner image names contain nested paths. Sibling images inside that repository cannot become catalog build destinations.

## GPU host setup (2026-10-02)

A GPU Batch VM runs one more root script before the metadata guard. It first sets a fixed system `PATH`, because Batch gives scripts none and `nvidia-container-cli` fails without one. It then installs NVIDIA Container Toolkit at a pinned `1.20.0-1` from NVIDIA's apt repository, then restarts dockerd. The repository's signing key file is downloaded and must match a SHA-256 pinned in `client.py` (`NVIDIA_TOOLKIT_KEY_SHA256`) before apt trusts it, so a publisher that swaps the key cannot get packages installed; a rotated key fails the task until the pin is updated. The guard still runs after it, so contributed containers lose the metadata address as before.

## Host CA refresh (2026-10-26)

Every Batch VM runs one root script before any other: `HOST_CA_REFRESH` in `client.py` installs Debian's current `ca-certificates` from the image's signed apt sources and restarts dockerd. Google's `batch-debian-12-official` 20261016 ships `20250419~deb12u1`, which still trusts `emSign ECC Root CA - G3` (GHSA-6q48-6c7w-9gw2); pulls are pinned by digest, but dockerd sends its Artifact Registry token over TLS, so a certificate forged under G3 could capture that token. The script is best effort: when apt fails, the task runs on with the image's bundle and logs `ge: the host CA refresh was skipped`.

## Signed runner publication authority (2026-10-02)

`RunnerImagePublication` v2 binds the provider, repository, contract, committed source, external key authority and immutable digest in an Ed25519 signature. Verification rejects altered or unsigned receipts. The key-generation helper refuses replacement and prints paths and the public fingerprint; private material is written with mode 0600.

Image reuse also verifies the provider bootstrap after checking matching contract labels. The foreign-entrypoint regression uses matching labels and requires the provider-entrypoint error, so a contract failure cannot mask removal of that guard.


The builder private key is a Restricted asset under TB13 and TM-17. Its compromise lets an attacker sign a shape-valid digest for every runtime trusting the corresponding public key; signatures alone do not contain that blast radius.

Keep the publication private key on the signing controller and deny that controller runner-repository writes. Grant those writes only to the managed build service account; give it no publication or evaluator admission private key. Both identities remain separate from catalog scripts and API/job workers. Catalog startup refuses either the publication or evaluator admission private-key setting before connection and activity construction. Execution and allowance recovery share one exact provider-build identity comparator. This layer implements receipt verification and key generation; deployment isolation and runtime adoption are enabled by later stack layers and must be verified before activation.

Generate each publication/admission pair once with `runner_publication_keys.py`
and upload its halves to their existing Secret Manager containers. Main-VM boot
installs publication public and admission private trust; signer startup fetches
publication private and admission public trust, validates both, and switches its
state directory only after the complete pair is ready. Existing matching pairs
are reused on deploy. No production key installation depends on a Mac.

For suspected compromise, stop the signer and new phase admission, replace the key pair and distribute the new public key to every verifier, then restart those processes to clear retained trust and re-publish approved toolchains. The authority fingerprint changes workflow/publication identities, so receipts from the revoked authority cannot satisfy new requests; old public keys must be removed from every runtime. Already launched VMs require a separate incident decision because rotation does not replace running workloads.

Owner: Build/security. Required deployment proof: private-key access boundaries, registry writer IAM, complete public-key replacement and rejection of an old-authority receipt. This note records the response procedure, not an executed rotation or deployed IAM verification.

Runner signing requires explicit managed Cloud Build project, location, source bucket, dedicated build service account and immutable toolchain image settings before polling. It has no persistent SSH execution route. Selected code runs only on a fresh managed VM/daemon; source cannot plant HOME, toolchain or Docker state for a later build.

The trusted controller stages exact authorized GE and Harbor Git bundles without host configuration or credentials, generates the build instructions, and records submission intent before create. Retries rejoin an accepted job rather than duplicating an uncertain submission. Service-owned output digests undergo independent registry inspection before local signing. Each controller inspection refreshes ADC into a private temporary Docker configuration, authenticating only the configured Artifact Registry host; its identity needs runner-repository Reader access and must be denied writes. Guest HOME, uv cache, Docker config and TMPDIR are fresh; successful checkout is a hard precondition.

The managed build service account has short-lived credentials scoped to staged source, required image reads, runner output writes and logs. These tokens can be exfiltrated until expiry; they are not single-use. No signer key or controller Git/cloud credential is transferred. IAM denial, build-service-account registry auth, toolchain image publication and cloud runtime readiness require separate deployment verification; offline fixtures prove the generated boundary and retry protocol only.

Runner image dependency installation preserves the selected lockfile's artifact hashes and requires matching SHA256 bytes and binary wheels before installation. The contract binds each logical requirement and marker to its permitted hashes; substituting a same-version wheel, omitting its hash or falling back to an sdist fails before the trusted build can publish an image. The runtime export excludes the separately staged Harbor and RewardKit VCS packages. Workspace source wheels retain their separate source and wheel-manifest checks. This protects new builds; it does not attest dependency bytes in an older image retroactively.

### Runner build admission and runtime allowance

The evaluator worker signs the exact expected runner contract, committed source,
provider, repository and publication authority with a separate admission key. The
signer verifies that one-hour permission before registry/cloud operations. API
and catalog receive neither admission key; receipt trust and singleton workflow
identities remain unchanged. A generation-fenced GCS ledger permits one active
managed build globally. Daily build-count and reserved-runtime ceilings per
container image path are opt-in and unset by default. When configured, they
cover a rolling 24-hour window: failures count and exact intent rejoins do not.
Only exact provider terminal proof frees an abandoned slot; unknown acceptance
remains charged. Enabled ceilings bound submitted runtime resources, not exact
billing. Each build still has a finite timeout. Offline signature, generation-race
and terminal-recovery tests cover these boundaries; cloud provisioning and deployment remain unvalidated.

## Skill2Env conversion boundary

Skill2Env conversion was removed on 2026-11-21 (see [Skill2Env](skill2env-authoring.md)): no skill is imported or converted, no generation or validation container runs, and the API has no intake route. The generated tasks it left keep their tables, privacy triggers and database security-approval guard. Every launch of a committed version of one that resolves a sandbox, on every lane (a new job, run group or comparison, a Harbor check, a grading retry), passes the receipt gate first (`_require_generated_validation`): the origin row must hold the version's exact digest and either a validation receipt or creation evidence that names the same job, task digest and archive digest. A draft revision skips that lookup and runs as its submitter's own bytes (`_trusted_runtime`). An agent retry or a run-group retry copies its source job's sandbox settings and does not check the receipts again. Neither a receipt nor creation evidence grants publication or sharing approval, and no application code approves an existing generated task. A successor insertion or version link of a generated task inherits its private lineage. A pending sharing request keeps the runs of its selected trials out of owner deletion, and its withdraw route was removed.

On an on-demand task (2026-10-08) each agent may reach shared package and release hosts while it installs, and only its run's admitted route (gateway, BYO base URL or the chosen provider's endpoint) plus reviewed sign-in hosts while it runs. No provider endpoint opens at setup, so task data cannot reach an unselected provider; a compromised package or release host is TM-17's risk, not a new channel.

A Batch job request can carry an entrypoint override so a trusted launcher reuses an
image for another packaged runner module (`BatchJobRequest.entrypoint`). No launcher sets
it since the Skill2Env module it was added for was removed. Task files and user options
do not supply that command. Image inspection still verifies the selected image's
provider bootstrap, contract and signed replacement authority before launch.
The ordinary Batch image keeps its own publication authority.

## Task QA broker scope

Task QA uses the existing credential-bearing plugin sandbox described by TM-30.
Its launch switch defaults to Admins only; an admin can open it to Everyone or turn it
off. The trusted parent alone holds the generation
capability; model tools can read selected evidence and prepare prompt proposals.
Current and historical scopes are reauthorized, and approval compares exact base
digests before writing. Checkpoints exclude auth files and symlinks and mask known
credential material. These controls do not make provider credentials harmless
inside an egress-enabled agent process. See [Task QA](task-qa.md).


## Profile completion (2026-10-14)

Since 2026-10-15 an OIDC account needs a first and last name to contribute and nothing to
view: the API answers every read and refuses every write (403) until both names are saved,
for browser sessions and API keys on required and optional-user routes alike; saving the
profile itself stays open, and LinkedIn is optional. Local development fixtures are exempt. The fields are self-declared and confer no role or capability.
WorkOS profile recovery binds the exact configured provider and subject, preserves saved
names, and uses a signed token or authenticated WorkOS response for email. Typed email
cannot link accounts or replace the sign-in email. Existing queued work keeps its authority.

## Explicit benchmark grants

Benchmark grants resolve one active account by complete email, matched case-insensitively after trimming input whitespace and apply View or Edit to that benchmark and its current member tasks. Owners and operators manage grants; editors cannot re-share. The Share dialog suggests only accounts in the caller's shared organization (ADR-0038; until 2026-12-12 it listed every account that can sign in, with its email, to any benchmark owner). A grant still tells a share manager whether one typed email belongs to exactly one active account, and each email that does gets a grant its recipient sees. Ordinary execution evidence follows the grant across lanes, while owner-only execution evidence, unpublished draft groups and unapproved generated tasks remain excluded. Retry ancestry preserves access to the same pinned task version; a changed task version must also pass task visibility, so a private successor regrade does not inherit the old benchmark grant. Trial streams apply the grant to ordinary shared jobs and recheck authorization while open. Their cache keys distinguish jobs and trial names so one readable trial cannot authorize another. Revocation invalidates cached stream authorization locally and through PostgreSQL notifications, with the existing one-second TTL as fallback.

Benchmark-derived authoring writes lock the task family identity, task/draft rows and granting benchmark rows before rechecking edit access. Grant downgrade, revocation, archive and member removal therefore complete before that check or wait for the write transaction. Task locks use NO KEY UPDATE so launch foreign-key reads remain compatible; the identity lock preserves deletion ordering.

## Owner-published forks

Only the contributor can publish or withdraw a fork version under the task row lock.
Before publishing to `public_fork`, `fork_lineage_publishable` (`visibility.py`)
checks the original parent and every recorded update through the requested
version on the same fork line. It requires the publisher to own each private ancestor (stopping at an approved `benchmark`, accepted
`listed`, `public_fork`, `returned_fork`, or live published benchmark member,
and failing closed on missing or cyclic ancestors), so forking another
contributor's shared, organization, or benchmark-Edit task cannot expose its
bundle to all signed-in accounts. On a `public_fork` or a version covered by
`public_task()`, a same-version update cannot change the files and must pass
the ancestor check with the proposed source included alongside the current
ones. Unpublishing to `private` skips this ancestor
check. Publication opens the version and its files to signed-in readers on every
lane. Signed-in writers may fork it. Publication grants no run, gate or edit rights. The generated-task security
check applies before publication. [Private forks](../adrs/adr-0065-private-forks.md)
lists the independent grants that survive withdrawal.

## Published custom benchmarks (2026-11-05)

Publishing gives every signed-in account a View grant on the benchmark, plus run and fork rights over its
members (`okf/datasets/custom-benchmarks.md`, Publishing). Anyone signed in can then run another user's tasks
on their own credentials, so a malicious member could try to read what the agent environment holds. Only
admins publish today; an owner's request will need a security scan before approval. Publishing refuses
unapproved generated members by their task's `generated_origin` mark, and owner-only and
draft groups stay private. Signed-out visitors get nothing.
While a benchmark is live and published, its evaluation and board scopes use `shared_group(None)` and `shared_group_scope` (plus anchored non-direct trial lineage checks) for every principal, so owner-only, draft, unapproved-slot and private cross-version regrade trials never enter public boards while direct-slot superseded-version trials stay counted (STA-1036..1039).
Publish and unpublish clear cached stream grants on every replica. For a repository-kept benchmark, every
reader's Prompts reads fetch the repository's declared prompt files with the owner's GitHub App installation
token; `read_prompt_file` serves no other path. Archiving or deleting a published benchmark closes it to
everyone but the owner, editors and admins.

## Zero pilot replica privilege (2026-10-18)

The optional `ge-dev-zero` VM is a privileged database infrastructure boundary. Its separate IAM identity has Cloud SQL connector access and a PostgreSQL REPLICATION role, plus CREATE on the application database for Zero metadata schemas. Logical decoding can expose WAL beyond ordinary column SELECT grants. The publication allowlist limits this cache's configured replicated payload; it does not turn the replica credential into a tenant-scoped database identity. When the running Zero applies a release's added tables or columns in place, this login also holds `MAINTAIN` and `SELECT (ctid)` on those tables until a migration run finds the copy finished (2026-12-31, STA-1347), and the migrator can read the secret Zero checks on announced schema changes and the names of the columns Zero has yet to copy ([ADR-0123](../adrs/adr-0123-add-to-live-sync-in-place.md)).

Terraform leaves the pilot off. Production enablement requires explicit acceptance of that privileged replica identity and a reviewed Cloud SQL logical-decoding restart. The VM's attached identity receives only its own environment secret, registry reads, logging and Cloud SQL client/login roles. WorkOS/provider credentials, CAS and KMS access do not reach it; of the API's secrets it holds the sync signing secret alone (next paragraph). Node's Cloud SQL connector owns its protected Unix-socket driver adapter; connector enforcement remains REQUIRED.

Browser access uses five-minute read-only tokens and named query transformations bounded by the 256 KiB request body and each query's argument schema. Since 2026-11-29 (STA-71) Zero's query server validates the token itself with the API's signing secret, which the Zero VM's environment secret therefore holds, and reads the account's stored permission list, role and email (`users (user_id, permissions, role, email)`, a column grant to Zero's login outside the publication, listed as `server_reads` in `publication.json`). The same lookup reads the published `permissions_generation` counter for [reader leaderboard grants](../adrs/adr-0129-reader-page-grants.md#delivery-through-zero). After that lookup, optional signed-in run-list planning uses a count statement and at most one batched walk statement on the shared reader. Its failure leaves join selection to Zero's planner and the stored viewer-key predicates still apply. The email (2026-12-07, STA-65) only finds the organization invitations sent to that account, and the grant shows a compromised Zero VM nothing new, since the People directory already replicates every account's email. A compromised Zero VM could mint a sync token for any account; such a token is accepted only by Zero's query server (no API route reads one since 2026-11-30, STA-76), so it reads rows that VM's replica already holds and no REST route. Each published `users` row carries `user_id`, `display_name` and `role` (both since 2026-11-30, STA-129) and two counters (`display_scrub_generation`, and since 2026-11-29 `permissions_generation`). Any account whose stored list is not empty may ask `people.names` for the account ids it names and is sent those rows whole, inactive accounts included; before 2026-11-30 only a trial's scrub owner row reached another account. Name and role are what `GET /identity/names` already gives every signed-in member (the principal's rule, 2026-10-07). The two counters now reach the same readers: they say how many times an account's saved keys and its permission list have changed, and nothing either holds. No email, profile link or permission list is published from `users`, the query takes ids and lists no accounts, a visitor with no token is refused, and a deactivated account is refused from its next retransform. The query sets no maximum on ids, since no incident asks for one; the 256 KiB request limit sizes one request. Because a row is sent whole, a column added to the published `users` table reaches every signed-in member, so a field others must not read belongs in another table. Since 2026-12-02 (STA-217) the People directory is that table (`people_directory_rows`, `people_invitations`, `people_directory_state`): email, profile links, pending invitations and the deletion-sync row are published there, by a build with a People page (this repository publishes none of the three, and no organization invitation, since STA-1061 slice 1.14), and `people.accounts`, `people.invitations` and `people.state` return rows only when the viewer's stored list holds `audience:owner`, the same check `require_owner` uses (`people_owner`). A dev holds `audience:evidence` and not that key, so the replica sends the dev nothing. Run, job, run group, task and trial rows follow the stored list (run groups since STA-72, task and trial documents since STA-73, all 2026-11-29): an account's own loss of a key lands when its open tab sees its own `permissions_generation` move and mints a fresh token; a tab that does not cooperate is bounded by zero-cache's own 300 s re-transform and the token's five-minute expiry, since the five-second intervals were removed on 2026-11-30 (STA-76), and a run, group, task or trial whose access narrowed leaves when its rewritten keys reach the replica, which for a group is the worker's next pass over `run_group_keys`, for a task the writer's own commit (`task_keys`, written by database triggers), for a trial the run pass that answers the write (`trial_keys`, which a run whose rewrite fails loses), and no call to the API. Analyze boards and stored leaderboard pages with their evidence parts follow the stored list too (2026-11-30, STA-74; `analyze_board_keys`, `analyze_page_keys`): a narrowing reaches one when its key rows are rewritten, which [Zero display sync](zero-display-sync.md), Stored page keys, and [analyze board](analyze-board.md), Delivery through Zero, list case by case, the late ones included, and a page key names its coverage version, so no key written for an earlier version matches a page whose coverage grew. Since STA-1034-P2Z (2026-12-22) a published custom benchmark's shared Analyze answers are published too (`public_analyze_boards`, `public_analyze_states`, both keyed `audience:signed_in`): every signed-in account reads a grant's stored status and its main and judge document parts, evidence excluded, the judge's through the grant row's `judge_board_id` rather than the viewer's own board keys, and an unpublish, archive, access or document change withdraws the grant in the commit that makes it ([ADR-0061](../adrs/adr-0061-public-analyze-boards.md)). Campaign boards follow the stored list as well (2026-11-30, STA-75; `campaign_keys`, rewritten by database triggers as the writer's transaction commits): an unpublish, an archive, a delete or a member going private reaches the replica with the commit that makes it. Analysis files and improvement issues left Zero on 2026-11-30 (STA-76) and are read over REST under the live rule; `/sync/authorize` and the web bridge to it were removed, so the Zero VM calls no API route. This cannot recall content already downloaded by a disconnected client. The web build URL stays absent by default; tests and a responsive cache do not establish deployed IAM, WAL isolation, revocation latency or live browser acceptance. See [Zero display sync](zero-display-sync.md) and [pilot operations](../../infra/zero/README.md).

## Private CLI proxies (STA-852)

Public CLI runners receive the saved proxy client key and its full permissions.
Private runners receive a key derived from the client key and bound to the
credential ID, URL, network ID and vault reference. It opens the run's own models, or the
login's saved list when the run names none. The key of a package's own `start.sh` run opens
any model of that one proxy, until the run ends. The API verifies the key
and uses only the active stored destination. A composite owner foreign key prevents one
user from selecting another user's tailnet. Each userspace node only dials the
peer matching the saved DNS name. Both legs use HTTPS in production. The
Tailscale auth key travels to the local helper on stdin and stays out of the
gateway, sandbox, command arguments, environment and Zero.

## A workflow's team database (STA-1431)

The API connects to an address that a person typed, so saving one could be used to look
around inside the app's network. A public name is looked up once and refused unless every
address is public, addresses that NAT64 turns into private ones included; the login then
goes to those addresses and to no other. The table takes one DNS name and nothing libpq
would read as several hosts or a folder. A closed port, silence and a server that isn't
Postgres are answered alike; how long the answer takes can still tell a closed port from
silence, at public addresses that anyone can try. TLS with a checked certificate is
required, so neither the password nor the rows cross the internet in plain text. A private
server is reached only over the owner's own Tailscale network, on a node that ends with the
try. The driver's error text names the address and the login, and is neither returned nor
logged.

The app requires a password on every public save. With a `.ts.net` name and the
owner's saved Tailscale key, an empty or omitted password requests a passwordless login.
The check uses `require_auth=none` so a password challenge cannot draw on the app's
environment or password file. The vault holds the submitted password or an empty string.
Pages receive neither. Replacing or removing a connection, or deleting its workflow, hands the old
password to the cleanup that deletes it. Refinement jobs are given it as TM-40 describes.

Copying a saved connection (STA-1909) requires a browser session and ownership of
both workflows. The request cannot override the server, CA, key or login. The app
checks the stored connection as it does a manual save and compares the source,
including its vault reference, again before writing a fresh password entry.

## Grader credential boundary (2026-12-18, ADR-0066)

Raw non-proxied judge credentials (`OAUTH_SUBSCRIPTION`, non-gateway `API_KEY`,
and public `API_PROXY` without a private `tailnet_id`) are refused on every
lane (`docker`, `gke`, `gcpbatch`) unless the submitter owns the task or draft
(`contributor_id == submitted_by`), the task is `ReviewState.ACCEPTED`, or the
task has `TaskVisibility.BENCHMARK`. Admins get no bypass. API admission checks
every `CredentialRole.JUDGE` entry point (`submit_task_job`, `retry_agent_job`,
`retry_grading_job`, run-group slot retries, validity gates, and Harbor checks,
where unowned unreviewed presses skip raw auto-pick and refuse explicit raw
overrides). The worker re-checks before `resolve_job_credentials` (checking
`DraftRevisionRun` before any base `task_id`) and fails unstarted with
`credential_unusable`. Gateway-routed BYOK API judges and private signed
`API_PROXY` judges remain allowed; moving gateway virtual keys off the verifier
container onto a host-side per-verify proxy is tracked as Phase 2.
