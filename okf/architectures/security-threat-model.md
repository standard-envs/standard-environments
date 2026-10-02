---
type: architecture
title: "General Environments Threat Model"
description: "Living threat model for the multi-user benchmark, agent execution, credential routing, evidence, and cloud-control surfaces of General Environments."
tags:
  - security
  - threat-model
  - stride
  - multi-tenant
  - agentic-ai
  - supply-chain
status: draft
sources:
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
  by: "claude/cli-model-lists"
  at: "2026-10-03T01:50:00Z"
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-03T03:10:00Z"
  details: "Restacked on main after #656 (2026-10-02): both sides kept; PR 625 review (2026-10-02): read cli_listing.list_with_cli; rotation() reads the sign-in text before the finally's rmtree, and the vault write happens in the caller after return; the CLI-homes row now states that order and the crash window. Restacked on main after #656 (2026-10-02): both sides kept; PR 625 review (2026-10-02): the vendor CLI model-list row now says the main VM's listing path seeds the user's own codex sign-in (subscription auth.json or API key form) and hands back a rotated sign-in on success or failure; read against cli_listing.list_with_cli, _seeded and _rotated. Restacked on main after #656 (2026-10-02): both sides kept; Stale-claim repair (2026-10-02): read the KMS row, TB3, TM-03 and the credential-cap row against factory.build_secret_store, adapters/kms_secrets.py, infra/main-vm/env.example (GE_SECRETS__BACKEND=kms) and credentials._reject_over_cap; other rows not re-read. Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Earlier: EC2 lane layer 2 (2026-10-02): read against harbor_plugin_shim._agent_session_state / ec2_session_state (subprocess, PATH-only env), evidence._SUPPORTED_ENVIRONMENT_TYPES and local_runner's binding (no AWS material in Harbor's environment); test_harbor_ec2_attestation.py green. Earlier: Store nothing, layer 2 (SN-U2..U5, 2026-10-02): compose_networks.validate_compose_networks and _escapes_task_directory now take a TaskPath so the same Compose refusals run on a stored task's in-memory tree; re-read the phase-scoped credentials row against compose_networks.py, the refusals it describes are unchanged. Attestation only. Stale-claim repair (2026-10-02, external repository review): the KMS secret-store row is Implemented, not Required/refused; TB3, TM-03 and its mitigation name the KMS envelope store; the per-user credential cap row is Implemented, not Documented. Earlier: Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. AWS Batch retired (2026-10-02): checked each AWS mention against the change (aws_batch package, AwsBatchRunner, S3 storage, infra/awsbatch and the ge-aws-registry pool all deleted; the puller grant and LocalHarborRunner role channels unchanged). No control was weakened: every removed sentence described the retired lane only. agy release digests (2026-10-02): TM-17's controls name the digest-checked agy install; read against local_runner._admit_harness_version, harness_releases.admits_release_digests and the installed Harbor antigravity_cli.py; test_local_runner digest refusals red before, green after. Earlier: CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: OpenRouter drift threshold (2026-09-30, parity lane B review finding): the ticket-169 control row adds that a refresh dropping more than max(5, a tenth) of eligible rows fails closed; read against _normalize. Earlier: OpenRouter row tolerance (2026-09-30, parity lane B): the ticket-169 control row now says one row whose schema or price fails is dropped alone, while body bounds, duplicate ids and a body with no usable row still fail closed; read against _normalize and prepare_run in direct_openrouter_gateway.py. Earlier: Sign-in required (2026-09-30): the visitor bullet and the closing sentence rewritten, read against api/ge/[...path]/route.ts, api-transport.ts (forwardVisitorRequest removed), deps.py OptionalUser and startup.sh's tunnel ingress to port 3000. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: TM-27 role isolation (2026-09-29): re-read LocalHarborRunner role channels, the GCP metadata guard, task Compose host-control refusal, and their focused tests; corrected the prior runner-VM versus contributed-container conflation. Earlier: Main VM layer 3 (2026-09-28): added the D6 control row, read against Settings.local_temporal_is_loopback, test_config_factory and infra/beast/env.example. Earlier: Invite friends (2026-09-25): read against api-transport.forwardVisitorRequest and auth-config.isVisitorApiPath. Earlier: Invite friends (2026-09-25): read against deps.get_optional_user, visible_to/job_visible_to, api-transport forwardVisitorRequest, ports/identity.py and platform_spend.py; test_runs_surface and test_dataset_reads_api visitor tests green. Earlier: Runner code per job (2026-09-23): the runner-image contract row now states the toolchain contract (Harbor pin, requirements digest, bootstrap digest), refusal of an unlabelled image (previously a Required gap) and the bootstrap's digest check; re-read against runner_contract.py and runner_bootstrap.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): new bullet on harness version strings -- Harbor installers splice them into shell unquoted, so the API admits only cataloged releases and the runner re-checks the release shape and a safe character set. Read against services/harness_releases.py and adapters/local_runner.py. Earlier: Ticket 450 (2026-09-22, controller): TB12 and the live-relay control row now name the boundary object (LiveStepBatch, restart: true) alongside a step-1 batch as what restarts a relay read, since LiveRelayPush writes one on a fresh push's first sync when the store already holds a prior sequence (a retry that dies before its own first step); re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 443 Codex round 1 (five P1, all verified in code and corrected): since 445 the API reads the relay straight from the bucket per request (LiveRelayReader) and the worker pull this review first described no longer exists, so TB12 and TM-25 now model VM -> object store -> API and TM-15 returns to 16 Critical; the dev-header validator compares a configuration label that defaults to local, not the bind address, so the acceptance's compensating control is stated as such and a bind guard is Required under TM-01; an image missing a contract label is not refused (image_contract_digest returns None), recorded as a limitation and a Required treatment under TM-17; the console's 2,048-row cap applies after conversion, recorded as a limitation; the GCP lane writes one SecretPayload carrying both the agent and the judge credential and the agent phase receives both (the AWS lane refuses), recorded as TM-27 High, Required. Then as before: 90-day review at a418de7f (2026-09-19): answered the five review questions against every main merge since the 2026-09-03 baseline. Added TB12 (agent VM live publication to the worker) and the named object store to the diagram; added TM-25 (live relay abuse by a compromised VM, Implemented budgets read in live_relay.py and its tests) and TM-26 (the agent phase's gateway key can reach the judge alias, Required, ticket 447); recorded the console, stream and relay bounds, the runner contract digest, the dev-header settings validator, the per-user credential cap and the subscription concurrency cap; renewed the review dates that lapsed on 09-10 and 09-17; the development-header risk acceptance expired 2026-09-17 and is renewed to 2026-12-18 by the principal's merge of this review, with the local-only validator as its compensating control. Evidence: source read of live_relay.py, live_trajectory.py, job_logs.py, runner_contract.py, config.py, hooks.ts and trajectory-turns.ts; relay, worker durability and web suites green on the 414 heads; OKF pages cited for controls not re-proven here. No deployed IAM, bucket policy or network policy was inspected. Earlier: 2026-09-18: the dependency-policy control row now states its fence. `scripts/check_dependency_policy.py` enumerated manifests with `Path.rglob`, so a push from the root checkout policed 569 entries under the git-ignored `.ge-data` and `.harbor`; it now reads `git ls-files` (tracked files only, principal's ruling). Verified by running old and new scripts against the root checkout (569 violations, then 0) and by two new tests in cli/tests/test_dependency_policy.py. Only that table row was re-read. Earlier: endpoint re-probe on read (head 4588edea, 2026-09-16T21:09:17Z): the roster route (and judges) re-probes the caller's stale public endpoints before building the self-hosted catalog, using the caller's own stored token, once per 30-minute window with a 2-minute per-process backoff after a failure; no admission, routing, or trust boundary changed (the probe path is the existing manual refresh); API endpoint/self-hosted/roster/judge suites 149 green; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: implementation inspection of the OpenRouter catalog fetch and search endpoint; re-attested for ticket 193, which added a credential-less fetch mode to direct_openrouter_gateway.py (same bounded transport, SSRF-safe resolver, and safety ceilings this page documents, gated by the openrouter row's own catalog_public fact rather than a caller's key) and changed GET /agents/openrouter/models (services/api/src/ge_api/routers/agents.py) to answer a credential-less caller from that catalog; re-attested again for ticket 402, which added an ApiKeyAuthenticator protocol to ports/identity.py backing a durable, hashed api_keys table (services/api/src/ge_api/services/api_keys.py) that replaces the guessable dev-header derivation for non-dev backends -- no change to the identity port's existing threat surface; re-attested a third time for the 402 post-merge hardening pass, which moved TM-01 and the confirmed-controls table from describing OIDC/API-key verification as an unmitigated gap to the implemented control (RS256 verification, salted-SHA-256 keys, `hmac.compare_digest`, an OIDC-only factory wiring in adapters/factory.py, and an atomic conditional `last_used_at` UPDATE in api_keys.py replacing a read-then-write race), and added an operator-CLI check that refuses `users set-role`/`api-key issue` for a user whose sole identity has been tombstoned by the WorkOS deletion feed (source-read against cli.py, api_keys.py, config.py, and their passing focused pytest suites -- test_api_keys.py, test_cli_users.py, test_identity_lifecycle.py, packages/ge-core/tests/test_config.py -- rather than a fresh runtime probe) CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: TM-27 now distinguishes the trusted GCP runner's combined secret from the contributed agent container: role channels, metadata isolation, and Compose host-control refusal keep judge credentials out of agent code; separate per-phase secrets remain defense in depth. Earlier: Earlier: PR 625 review (2026-10-02): the vendor CLI model-list row now says the main VM's listing path seeds the user's own codex sign-in (subscription auth.json or API key form) and hands back a rotated sign-in on success or failure; read against cli_listing.list_with_cli, _seeded and _rotated. Earlier: AWS Batch retired (2026-10-02): checked each AWS mention against the change (aws_batch package, AwsBatchRunner, S3 storage, infra/awsbatch and the ge-aws-registry pool all deleted; the puller grant and LocalHarborRunner role channels unchanged). No control was weakened: every removed sentence described the retired lane only. agy release digests (2026-10-02): TM-17's controls name the digest-checked agy install; read against local_runner._admit_harness_version, harness_releases.admits_release_digests and the installed Harbor antigravity_cli.py; test_local_runner digest refusals red before, green after. Earlier: CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: OpenRouter drift threshold (2026-09-30, parity lane B review finding): the ticket-169 control row adds that a refresh dropping more than max(5, a tenth) of eligible rows fails closed; read against _normalize. Earlier: OpenRouter row tolerance (2026-09-30, parity lane B): the ticket-169 control row now says one row whose schema or price fails is dropped alone, while body bounds, duplicate ids and a body with no usable row still fail closed; read against _normalize and prepare_run in direct_openrouter_gateway.py. Earlier: Sign-in required (2026-09-30): the visitor bullet and the closing sentence rewritten, read against api/ge/[...path]/route.ts, api-transport.ts (forwardVisitorRequest removed), deps.py OptionalUser and startup.sh's tunnel ingress to port 3000. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: TM-27 role isolation (2026-09-29): re-read LocalHarborRunner role channels, the GCP metadata guard, task Compose host-control refusal, and their focused tests; corrected the prior runner-VM versus contributed-container conflation. Earlier: Main VM layer 3 (2026-09-28): added the D6 control row, read against Settings.local_temporal_is_loopback, test_config_factory and infra/beast/env.example. Earlier: Invite friends (2026-09-25): read against api-transport.forwardVisitorRequest and auth-config.isVisitorApiPath. Earlier: Invite friends (2026-09-25): read against deps.get_optional_user, visible_to/job_visible_to, api-transport forwardVisitorRequest, ports/identity.py and platform_spend.py; test_runs_surface and test_dataset_reads_api visitor tests green. Earlier: Runner code per job (2026-09-23): the runner-image contract row now states the toolchain contract (Harbor pin, requirements digest, bootstrap digest), refusal of an unlabelled image (previously a Required gap) and the bootstrap's digest check; re-read against runner_contract.py and runner_bootstrap.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): new bullet on harness version strings -- Harbor installers splice them into shell unquoted, so the API admits only cataloged releases and the runner re-checks the release shape and a safe character set. Read against services/harness_releases.py and adapters/local_runner.py. Earlier: Ticket 450 (2026-09-22, controller): TB12 and the live-relay control row now name the boundary object (LiveStepBatch, restart: true) alongside a step-1 batch as what restarts a relay read, since LiveRelayPush writes one on a fresh push's first sync when the store already holds a prior sequence (a retry that dies before its own first step); re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 443 Codex round 1 (five P1, all verified in code and corrected): since 445 the API reads the relay straight from the bucket per request (LiveRelayReader) and the worker pull this review first described no longer exists, so TB12 and TM-25 now model VM -> object store -> API and TM-15 returns to 16 Critical; the dev-header validator compares a configuration label that defaults to local, not the bind address, so the acceptance's compensating control is stated as such and a bind guard is Required under TM-01; an image missing a contract label is not refused (image_contract_digest returns None), recorded as a limitation and a Required treatment under TM-17; the console's 2,048-row cap applies after conversion, recorded as a limitation; the GCP lane writes one SecretPayload carrying both the agent and the judge credential and the agent phase receives both (the AWS lane refuses), recorded as TM-27 High, Required. Then as before: 90-day review at a418de7f (2026-09-19): answered the five review questions against every main merge since the 2026-09-03 baseline. Added TB12 (agent VM live publication to the worker) and the named object store to the diagram; added TM-25 (live relay abuse by a compromised VM, Implemented budgets read in live_relay.py and its tests) and TM-26 (the agent phase's gateway key can reach the judge alias, Required, ticket 447); recorded the console, stream and relay bounds, the runner contract digest, the dev-header settings validator, the per-user credential cap and the subscription concurrency cap; renewed the review dates that lapsed on 09-10 and 09-17; the development-header risk acceptance expired 2026-09-17 and is renewed to 2026-12-18 by the principal's merge of this review, with the local-only validator as its compensating control. Evidence: source read of live_relay.py, live_trajectory.py, job_logs.py, runner_contract.py, config.py, hooks.ts and trajectory-turns.ts; relay, worker durability and web suites green on the 414 heads; OKF pages cited for controls not re-proven here. No deployed IAM, bucket policy or network policy was inspected. Earlier: 2026-09-18: the dependency-policy control row now states its fence. `scripts/check_dependency_policy.py` enumerated manifests with `Path.rglob`, so a push from the root checkout policed 569 entries under the git-ignored `.ge-data` and `.harbor`; it now reads `git ls-files` (tracked files only, principal's ruling). Verified by running old and new scripts against the root checkout (569 violations, then 0) and by two new tests in cli/tests/test_dependency_policy.py. Only that table row was re-read. Earlier: endpoint re-probe on read (head 4588edea, 2026-09-16T21:09:17Z): the roster route (and judges) re-probes the caller's stale public endpoints before building the self-hosted catalog, using the caller's own stored token, once per 30-minute window with a 2-minute per-process backoff after a failure; no admission, routing, or trust boundary changed (the probe path is the existing manual refresh); API endpoint/self-hosted/roster/judge suites 149 green; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: implementation inspection of the OpenRouter catalog fetch and search endpoint; re-attested for ticket 193, which added a credential-less fetch mode to direct_openrouter_gateway.py (same bounded transport, SSRF-safe resolver, and safety ceilings this page documents, gated by the openrouter row's own catalog_public fact rather than a caller's key) and changed GET /agents/openrouter/models (services/api/src/ge_api/routers/agents.py) to answer a credential-less caller from that catalog; re-attested again for ticket 402, which added an ApiKeyAuthenticator protocol to ports/identity.py backing a durable, hashed api_keys table (services/api/src/ge_api/services/api_keys.py) that replaces the guessable dev-header derivation for non-dev backends -- no change to the identity port's existing threat surface; re-attested a third time for the 402 post-merge hardening pass, which moved TM-01 and the confirmed-controls table from describing OIDC/API-key verification as an unmitigated gap to the implemented control (RS256 verification, salted-SHA-256 keys, `hmac.compare_digest`, an OIDC-only factory wiring in adapters/factory.py, and an atomic conditional `last_used_at` UPDATE in api_keys.py replacing a read-then-write race), and added an operator-CLI check that refuses `users set-role`/`api-key issue` for a user whose sole identity has been tombstoned by the WorkOS deletion feed (source-read against cli.py, api_keys.py, config.py, and their passing focused pytest suites -- test_api_keys.py, test_cli_users.py, test_identity_lifecycle.py, packages/ge-core/tests/test_config.py -- rather than a fresh runtime probe) CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: TM-27 now distinguishes the trusted GCP runner's combined secret from the contributed agent container: role channels, metadata isolation, and Compose host-control refusal keep judge credentials out of agent code; separate per-phase secrets remain defense in depth. Earlier: Earlier: PR 625 review (2026-10-02): read cli_listing.list_with_cli; rotation() reads the sign-in text before the finally's rmtree, and the vault write happens in the caller after return; the CLI-homes row now states that order and the crash window. PR 625 review (2026-10-02): the vendor CLI model-list row now says the main VM's listing path seeds the user's own codex sign-in (subscription auth.json or API key form) and hands back a rotated sign-in on success or failure; read against cli_listing.list_with_cli, _seeded and _rotated. agy release digests (2026-10-02): TM-17's controls name the digest-checked agy install; read against local_runner._admit_harness_version, harness_releases.admits_release_digests and the installed Harbor antigravity_cli.py; test_local_runner digest refusals red before, green after. Earlier: CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: OpenRouter drift threshold (2026-09-30, parity lane B review finding): the ticket-169 control row adds that a refresh dropping more than max(5, a tenth) of eligible rows fails closed; read against _normalize. Earlier: OpenRouter row tolerance (2026-09-30, parity lane B): the ticket-169 control row now says one row whose schema or price fails is dropped alone, while body bounds, duplicate ids and a body with no usable row still fail closed; read against _normalize and prepare_run in direct_openrouter_gateway.py. Earlier: Sign-in required (2026-09-30): the visitor bullet and the closing sentence rewritten, read against api/ge/[...path]/route.ts, api-transport.ts (forwardVisitorRequest removed), deps.py OptionalUser and startup.sh's tunnel ingress to port 3000. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: TM-27 role isolation (2026-09-29): re-read LocalHarborRunner role channels, the GCP metadata guard, task Compose host-control refusal, and their focused tests; corrected the prior runner-VM versus contributed-container conflation. Earlier: Main VM layer 3 (2026-09-28): added the D6 control row, read against Settings.local_temporal_is_loopback, test_config_factory and infra/beast/env.example. Earlier: Invite friends (2026-09-25): read against api-transport.forwardVisitorRequest and auth-config.isVisitorApiPath. Earlier: Invite friends (2026-09-25): read against deps.get_optional_user, visible_to/job_visible_to, api-transport forwardVisitorRequest, ports/identity.py and platform_spend.py; test_runs_surface and test_dataset_reads_api visitor tests green. Earlier: Runner code per job (2026-09-23): the runner-image contract row now states the toolchain contract (Harbor pin, requirements digest, bootstrap digest), refusal of an unlabelled image (previously a Required gap) and the bootstrap's digest check; re-read against runner_contract.py and runner_bootstrap.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): new bullet on harness version strings -- Harbor installers splice them into shell unquoted, so the API admits only cataloged releases and the runner re-checks the release shape and a safe character set. Read against services/harness_releases.py and adapters/local_runner.py. Earlier: Ticket 450 (2026-09-22, controller): TB12 and the live-relay control row now name the boundary object (LiveStepBatch, restart: true) alongside a step-1 batch as what restarts a relay read, since LiveRelayPush writes one on a fresh push's first sync when the store already holds a prior sequence (a retry that dies before its own first step); re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 443 Codex round 1 (five P1, all verified in code and corrected): since 445 the API reads the relay straight from the bucket per request (LiveRelayReader) and the worker pull this review first described no longer exists, so TB12 and TM-25 now model VM -> object store -> API and TM-15 returns to 16 Critical; the dev-header validator compares a configuration label that defaults to local, not the bind address, so the acceptance's compensating control is stated as such and a bind guard is Required under TM-01; an image missing a contract label is not refused (image_contract_digest returns None), recorded as a limitation and a Required treatment under TM-17; the console's 2,048-row cap applies after conversion, recorded as a limitation; the GCP lane writes one SecretPayload carrying both the agent and the judge credential and the agent phase receives both (the AWS lane refuses), recorded as TM-27 High, Required. Then as before: 90-day review at a418de7f (2026-09-19): answered the five review questions against every main merge since the 2026-09-03 baseline. Added TB12 (agent VM live publication to the worker) and the named object store to the diagram; added TM-25 (live relay abuse by a compromised VM, Implemented budgets read in live_relay.py and its tests) and TM-26 (the agent phase's gateway key can reach the judge alias, Required, ticket 447); recorded the console, stream and relay bounds, the runner contract digest, the dev-header settings validator, the per-user credential cap and the subscription concurrency cap; renewed the review dates that lapsed on 09-10 and 09-17; the development-header risk acceptance expired 2026-09-17 and is renewed to 2026-12-18 by the principal's merge of this review, with the local-only validator as its compensating control. Evidence: source read of live_relay.py, live_trajectory.py, job_logs.py, runner_contract.py, config.py, hooks.ts and trajectory-turns.ts; relay, worker durability and web suites green on the 414 heads; OKF pages cited for controls not re-proven here. No deployed IAM, bucket policy or network policy was inspected. Earlier: 2026-09-18: the dependency-policy control row now states its fence. `scripts/check_dependency_policy.py` enumerated manifests with `Path.rglob`, so a push from the root checkout policed 569 entries under the git-ignored `.ge-data` and `.harbor`; it now reads `git ls-files` (tracked files only, principal's ruling). Verified by running old and new scripts against the root checkout (569 violations, then 0) and by two new tests in cli/tests/test_dependency_policy.py. Only that table row was re-read. Earlier: endpoint re-probe on read (head 4588edea, 2026-09-16T21:09:17Z): the roster route (and judges) re-probes the caller's stale public endpoints before building the self-hosted catalog, using the caller's own stored token, once per 30-minute window with a 2-minute per-process backoff after a failure; no admission, routing, or trust boundary changed (the probe path is the existing manual refresh); API endpoint/self-hosted/roster/judge suites 149 green; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: implementation inspection of the OpenRouter catalog fetch and search endpoint; re-attested for ticket 193, which added a credential-less fetch mode to direct_openrouter_gateway.py (same bounded transport, SSRF-safe resolver, and safety ceilings this page documents, gated by the openrouter row's own catalog_public fact rather than a caller's key) and changed GET /agents/openrouter/models (services/api/src/ge_api/routers/agents.py) to answer a credential-less caller from that catalog; re-attested again for ticket 402, which added an ApiKeyAuthenticator protocol to ports/identity.py backing a durable, hashed api_keys table (services/api/src/ge_api/services/api_keys.py) that replaces the guessable dev-header derivation for non-dev backends -- no change to the identity port's existing threat surface; re-attested a third time for the 402 post-merge hardening pass, which moved TM-01 and the confirmed-controls table from describing OIDC/API-key verification as an unmitigated gap to the implemented control (RS256 verification, salted-SHA-256 keys, `hmac.compare_digest`, an OIDC-only factory wiring in adapters/factory.py, and an atomic conditional `last_used_at` UPDATE in api_keys.py replacing a read-then-write race), and added an operator-CLI check that refuses `users set-role`/`api-key issue` for a user whose sole identity has been tombstoned by the WorkOS deletion feed (source-read against cli.py, api_keys.py, config.py, and their passing focused pytest suites -- test_api_keys.py, test_cli_users.py, test_identity_lifecycle.py, packages/ge-core/tests/test_config.py -- rather than a fresh runtime probe) CLI homes (2026-09-30): one control row added for per-call vendor CLI homes under Settings.cli_home_root, read against model_catalogs.py _CachedCliCatalog._run, pinned_clis.py make_home/child_env/sweep_homes and config.py cli_home_root. Earlier: TM-27 now distinguishes the trusted GCP runner's combined secret from the contributed agent container: role channels, metadata isolation, and Compose host-control refusal keep judge credentials out of agent code; separate per-phase secrets remain defense in depth."
  method: "CLI model listing (2026-10-02): the CLI-homes control row names the sweep's seeded listing, refresh, write-back and live-credential fence; read against cli_model_listing._list_one and _write and cli_listing.list_with_cli; test_cli_model_listing's revoked-while-listing test green."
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
depends_on: []
implements: []
supersedes: []
---

# General Environments Threat Model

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
boundary. General Environments has different high-value boundaries: multiple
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
  the baseline and folded in: the AWS Batch execution lane (PR 248), durable
  API keys and the dev header's removal from the API contract (402, 403), the
  runner-image contract digest and Harbor pin (233c, 426), CheaperInference
  routing and the LiteLLM management/runtime split (338, 348, 357), the live
  relay and console (414), results living in the bucket and database with
  every failed run retryable (445), the per-user credential cap (424) and the
  subscription concurrency cap (429). Evidence basis unchanged: source and OKF
  documents; no deployed cloud configuration inspected.

## Scope

### In scope

- The web client, FastAPI API, local and Cloud SQL PostgreSQL metadata, local and GCS
  content-addressed storage, workers, Temporal orchestration, Harbor harnesses,
  local Docker execution, GCP Batch execution (AWS Batch retired 2026-10-02), agent and grader
  images, the per-job named object store the batch VMs publish live state to,
  provider/model gateways, self-hosted model relay, credential storage and
  transport, Restless request telemetry, run, trial and job-log streams,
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
| Restricted | API keys, OAuth and refresh tokens, gateway master keys, cloud credentials, relay connector tokens, signing/HMAC keys, and any such values missed by telemetry redaction | Never committed or logged; never returned after creation; one-time delivery of an enrollment secret is permitted only to its authorized owner over the protected creation response; never exposed across tenants/phases; encrypted or held in a private local store; revocable |
| Confidential | Private benchmark/task content, hidden tests, gold answers, user endpoints, trajectories, agent files, prompts, model responses, billing and usage records, and captured HTTP URLs, headers, bodies, user identifiers, and request metadata | Owner-scoped access; minimized provider disclosure; retention and deletion controls |
| Integrity-critical | Scores, reward details, run/trial state, manifests, digests, image references, provenance, attestations, audit events | Authenticated origin, immutable identity, replay resistance, internally consistent lineage |
| Availability-critical | API, queue/Temporal state, workers, CAS, database, relay, provider routes, GCP quotas/reservations | Bounded work, recovery, truthful status, cancellation, no orphaned spend |
| Public | Explicitly published benchmark metadata, public documentation, approved images/packages | Release gates; no Restricted or Confidential residue |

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
| Restless telemetry service | Receives sanitized API request and response captures | Confidential-data retention, missed-secret disclosure, unauthorized dashboard access, telemetry loss or tampering |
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
  RT[Restless telemetry service]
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
  API -->|TB11 sanitized request and response telemetry| RT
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
| TB6 Control plane to execution phase | Workload, image, credentials, configuration | Digest-pinned image; per-job identity; agent/judge secret separation; expiry; cleanup |
| TB7 Agent to grader | Files produced by hostile code | Explicit allowlist; size/count/type limits; scrub; digest; fresh grader; no executable trust inheritance |
| TB8 Runtime to model provider | Prompts, tools, credentials, responses, usage | Explicit route and credential binding; data-egress policy; timeout/budget; response treated as untrusted |
| TB9 Platform gateway/relay to user endpoint | User-selected network destination and model catalog | HTTPS or authenticated relay; probe-time DNS/IP validation and pinning; no probe redirects/private targets; serving-path egress enforcement required; scoped tokens; route ownership |
| TB10 Supply chain to runtime | Source, dependencies, actions, images, harnesses | Review, exact pins, age policy, digest/provenance verification, vulnerability response |
| TB12 Agent VM live publication to the API | Step batches, meta, a trial index and a log tail the agent VM writes under its job's phase prefix while the phase runs; since 445 the API reads them straight from the bucket on each trial-stream poll and job-log read, and nothing is mirrored to disk | The VM scrubs with its own secret payload before writing; the API treats every object as hostile: bounded reads per object (8 MiB batch, 64 KiB meta and index, 256 KiB tail), at most 64 batches and 32 MiB per trial per read, a 4,096-name discovery listing when the index is missing, a read that stops at the first unreadable batch and is streamed as degraded, a step-1 batch or a boundary object (`restart: true`, ticket 450) that starts the read over so one read never splices two executions, the prefix deleted with the job's scratch. Not present: a cap on concurrent relay-backed streams per viewer or per job, or a rate on bucket reads per job (Required, TM-25) |
| TB11 API to Restless telemetry | Allowlisted health-check URLs, headers, request/response bodies, route and timing metadata, and request ID | Default-deny route capture; redact before egress; treat captures as at least Confidential and any missed credentials as Restricted; minimize fields; restrict vendor/project access; define and verify retention and deletion; monitor upload failure without making telemetry authoritative |

### Restless telemetry data handling

The API selectively wraps `GET /health` and `GET /health/ready` without query
strings in `restless-sdk==0.1.0`. When `RESTLESS_KEY` is set, those captures are
uploaded to the external Restless ingress. Every other request bypasses the SDK.
The capture includes URLs, headers, bodies, method, status, timing, route/request
identifiers. Sanitized captures are therefore **Confidential** even when no
credential is present; any credential or other secret that redaction misses
remains **Restricted**.

The pinned SDK implements pre-upload, name-based redaction for a default set of
authentication headers, sensitive query parameters, and keys in JSON request
and response bodies. The integration also passes the `Authorization` header
through `restless_client.mask` for its grouping value. It does not infer an
owner before authentication has resolved a principal. Bodies are truncated
after redaction. The repository-owned allowlist limits capture to the two
health-check requests above; secret-bearing and principal-scoped routes,
including endpoint connector bootstrap and `/relay/plugin/{plugin_token}`, are
outside the capture boundary.

No Restless retention period, deletion workflow, tenant/project access policy,
residency commitment, or vendor-side purge evidence is confirmed in this
repository. Before enabling `RESTLESS_KEY` for hosted or Confidential workloads,
the Security/Platform owner must approve the data sent, establish least-
privilege dashboard and vendor access, set a bounded retention period, document
deletion triggers, and verify deletion (including backups) with the provider.
Until then, leaving `RESTLESS_KEY` unset is the required hosted default. This
boundary is part of TM-03 (a missed or retained credential), TM-11 (external
Confidential-data disclosure and retention), and TM-22 (useful but non-
authoritative monitoring whose upload, access, and alerting can fail).

## Confirmed and documented controls

| Control | State | Evidence and limit |
|---|---|---|
| Provider-independent `Principal`, roles, and capabilities | Implemented | `packages/ge-core/src/ge_core/ports/identity.py`; does not itself authenticate production users |
| Development identity accepts `X-Dev-User` and guessable local keys | Implemented, local-only | `packages/ge-core/src/ge_core/adapters/dev_identity.py` explicitly calls it unsafe on a reachable network; `Settings.dev_header_is_local_only` (`packages/ge-core/src/ge_core/config.py`) raises at startup when the backend is `dev_header` and `environment_name` is not `local`, but `environment_name` is a configuration label that defaults to `local` and is not tied to the bind address or the request peer, so an API bound to a LAN with the variable unset still accepts `X-Dev-User` from a direct caller; the header left the browser bridge (403, PR 277), which does not stop direct callers. A loopback or peer-address guard is Required (TM-01) |
| A laptop or worktree stack starting workflows in production's Temporal namespace | Implemented (main VM layer 3) | `Settings.local_temporal_is_loopback` (`packages/ge-core/src/ge_core/config.py`) refuses a non-loopback `GE_TEMPORAL__ENDPOINT` at startup when `environment_name` is `local` (D6), so a local stack's dispatcher, sweeps and workflows run against the local dev server only; the hosted server also demands a per-process client certificate. Like the `dev_header` guard it keys on the `local` label, so beast's production orchestrator names `prod` with OIDC identity (`infra/beast/env.example`). `test_config_factory` covers loopback, hosted and deployed endpoints |
| OIDC identity plus durable, hashed CLI/CI API keys (ticket 402) | Implemented | `packages/ge-core/src/ge_core/adapters/oidc_identity.py` verifies RS256 tokens against a pinned issuer/audience. `services/api/src/ge_api/services/api_keys.py` issues `ge-sk-<prefix>.<secret>` bearers, stores only a salted SHA-256 hash plus the lookup prefix, compares with `hmac.compare_digest`, and rewrites `last_used_at` through one conditional `UPDATE ... WHERE last_used_at IS NULL OR < cutoff` so concurrent requests produce a single write. `packages/ge-core/src/ge_core/adapters/factory.py` wires the key authenticator only onto the OIDC provider; the operator CLI (`ge-ingest users api-key issue/revoke`, `set-role`) issues, expires, and revokes keys, and refuses issuance under the `dev_header` backend or for a user whose sole identity has been tombstoned by the WorkOS deletion feed. |
| API resolves identity before route authorization | Implemented | `services/api/src/ge_api/deps.py`; individual owner/capability predicates still require continuous review |
| Opaque filesystem secret references with mode 0700 directory, mode 0600 files, atomic writes, and reference validation | Implemented, local-only | `packages/ge-core/src/ge_core/adapters/local_secrets.py`; plaintext remains readable to the process owner |
| Vendor CLI model lists (`codex`, `agy`) run each call in a fresh 0700 home under `Settings.cli_home_root` (`secrets_root/cli-homes`) with an allowlisted environment; agy's only file is the caller's own vault token at 0600, and the home and process group are removed on exit, timeout or cancel | Implemented (2026-09-30) | `packages/ge-core/src/ge_core/adapters/model_catalogs.py` `_CachedCliCatalog._run` and `packages/ge-core/src/ge_core/pinned_clis.py`; a crash mid-call leaves that one token file until the next catalog-service build sweeps homes older than ten minutes; the API catalog's `ge_core/cli_listing.py` `list_with_cli` seeds the user's own codex sign-in (a subscription's `auth.json`, or an API key as `{"OPENAI_API_KEY": ...}`) and hands back a sign-in the CLI rotated, on success or failure, so the caller writes it to the vault before the home is removed. The main VM's listing path (`ge_core/cli_listing.py` `list_with_cli`) does seed the user's own codex sign-in (a subscription's `auth.json`, or an API key as `{"OPENAI_API_KEY": ...}`) and hands back a sign-in the CLI rotated, on success or failure, so the caller writes it to the vault before the home is removed. Since 2026-10-02 the main VM's listing sweep (`ge_worker/cli_model_listing.py`, behind the production-only `GE_CLI_MODEL_LISTING_ENABLED`) runs the image's baked codex and agy in the same kind of home with the user's own sign-in, codex included: it refreshes a subscription due within an hour first and writes back a rotated sign-in, and it records a result only while the credential is unrevoked and still holds the secret it listed with; each sweep first removes the homes older than ten minutes that a killed run left (`pinned_clis.sweep_homes`), so a crash leaves a seeded sign-in on disk until the next sweep at most |
| KMS-backed general BYOK secret store | Implemented | `build_secret_store` returns `KmsSecretStore` for `GE_SECRETS__BACKEND=kms`: one AES-GCM-sealed object per secret in the vault bucket, its data key wrapped by Cloud KMS, both bound to the reference (`packages/ge-core/src/ge_core/adapters/kms_secrets.py`); the main VM and `.env.local.example` select it |
| Agent/grader phase separation and phase-scoped credentials | Documented | ADR-0004 and the GCP Batch architecture; deployment evidence must prove the image, IAM, secret, and handoff configuration |
| Content-addressed local/GCS storage, digest verification, and non-symlink materialization | Implemented | local and GCS storage adapters; availability and authorization around the bucket remain separate controls |
| Evidence identity, HMAC/digest checks, replay handling, and symlink-resistant reads | Implemented | `packages/ge-core/src/ge_core/harbor/evidence.py`; keys and authoritative status transitions remain high-value dependencies |
| Public self-hosted endpoint SSRF controls | Implemented for discovery probe; Required for model traffic | HTTPS-only validation, public-address resolution, pinned-IP probing, and redirect refusal protect discovery. LiteLLM subsequently re-resolves the hostname, so serving remains dependent on an enforced gateway-host egress policy or a pinned-IP serving transport. |
| Exact direct dependency pins and 14-day package release cooldown | Implemented | `scripts/check_dependency_policy.py`, Python `exclude-newer`, and pnpm `minimumReleaseAge`. The script polices only manifests git tracks (`git ls-files`), so ignored runtime data in a checkout (`.ge-data` task bundles, a vendored `.harbor`) is outside the fence; outside a git work tree it falls back to walking the directory |
| Output and exact-secret redaction | Implemented in multiple read/stream paths | Redaction is defense in depth, not permission to put secrets in output; new artifact paths must opt in correctly |
| Restless SDK telemetry redaction | Implemented in pinned SDK; vendor lifecycle controls Required | `services/api/src/ge_api/main.py` default-denies capture except for query-free `GET /health` and `GET /health/ready`, does not infer owner identity, and masks the grouping credential; `restless-sdk==0.1.0` applies default header and JSON body-key redaction before upload. Arbitrary-value redaction, vendor access control, retention, deletion, and purge verification are not confirmed. |
| Live relay from the batch VMs (414, read path reshaped by 445) | Implemented per read; stream admission Required | `packages/ge-core/src/ge_core/live_relay.py`: the VM pushes scrubbed step batches, meta, a trial index and a bounded log tail under `jobs/<job>/<phase>/live/`; `LiveRelayReader` in the API (`services/api/src/ge_api/services/trial_stream.py`, `job_logs.py`) reads them per request under `MAX_BATCHES_PER_READ` (64), `MAX_READ_BYTES` (32 MiB), `MAX_DISCOVERY_NAMES` (4,096) and the per-object caps, stops at an unreadable batch (`stalled_at`, streamed as degraded) and starts over on a step-1 batch or a boundary object (`restart: true`, ticket 450, covering a retry that dies before its own first step). No cap on concurrent relay-backed streams per viewer or job and no per-job read rate was found in this review. `packages/ge-core/tests/test_live_relay.py`; `okf/architectures/two-vm-gcp-batch.md`, `okf/architectures/aws-batch.md`. |
| Live and terminal transcript files are bounded on read (414) | Implemented | `packages/ge-core/src/ge_core/live_trajectory.py`: 2 MiB per step, 8 MiB per batch, 64 MiB per trajectory, 64 KiB meta, 4,096 output entries, 256 live streams per job; `services/api/src/ge_api/services/job_logs.py`: 256 KiB log tail, 32 MiB source, 16 MiB manifest, 128 log files, a read-admission gate. |
| Console rendering budgets (414 layer 4) | Implemented for the mount; conversion budget Required | `web/src/data/hooks.ts`: 200,000 characters per step text, 512 call rows per step with calls and unmatched results sharing the budget, 2,048 rows per transcript (newest kept, earlier counted), a failure-mark predicate that reads a result's two ends in place; `web/src/modules/transcript-viewer/trajectory-turns.ts` groups raw chunks in linear time. The 2,048-row cap applies after every step of a trajectory (bounded by the 4 MiB trace limit) has been sorted and converted, so the browser's work is linear in the trace, not fixed by the row cap; a budget applied before conversion is Required (TM-15). Tests named "(Codex, PR 420 r3–r7)" in `hooks.test.tsx` and `trajectory-turns.test.ts`. |
| Runner-image toolchain contract and per-job code (233c, 426, 2026-09-23) | Implemented | `packages/ge-core/src/ge_core/runner_contract.py`: the Harbor pin, the ge-core requirements digest and the bootstrap digest are baked as labels and compared at readiness and at every phase launch; a differing image, or one missing any label, is refused (`runner_image_behind_contract`), and an unreadable registry fails open. ge-core itself ships per job from the worker's checkout and the bootstrap (`runner_bootstrap.py`) refuses a wheel whose bytes do not match its digest before pip runs (`packages/ge-core/tests/test_runner_contract.py`, `test_runner_code.py`). The on-demand rebuild queue (233c-2) is removed. |
| Registered credentials per user are capped (424) | Implemented | `_reject_over_cap` in `services/api/src/ge_api/services/credentials.py` refuses a new credential at `Settings.max_credentials_per_user` active credentials, counted under `lock_secret_registry`; the settings route and `ge-ingest` import both pass the cap. |
| Subscription-routed runs carry a user-set concurrency cap (429) | Documented | `services/api/src/ge_api/services/agents.py` (`subscription_max_concurrency_default`); admission semantics per `okf/architectures/run-submission.md`. |
| LiteLLM management origin separated from the public runtime facade (357) | Documented | `okf/architectures/platform-gateway.md`: the management origin requires the master key; the runtime facade holds no secrets. Deployment configuration not inspected. |
| Phase-scoped credentials on the batch lane | Implemented | GCP's combined per-job payload reaches only the trusted host-network runner; `LocalHarborRunner._credential_channels` gives the contributed agent container only the agent role and the verifier only the judge role. The contributed container is bridged, cannot reach VM metadata, and cannot request host namespaces, privileges, capabilities, devices, or the Docker socket through task Compose. A separate GCP payload per phase remains useful defense in depth, not a prerequisite for result comparability (TM-27). |
| Results live in the bucket and database; a batch job's local tree is an ingest slice (445) | Documented | `okf/architectures/run-submission.md` and `okf/architectures/content-addressed-storage.md`; the finished-page read racing the scratch discard is open as ticket 449 (PR 442). |
| OpenRouter catalog fetch is bounded and fails closed (ticket 169) | Implemented | `packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py`: a 2 MB response-body cap and an 8192-row schema ceiling (`_CATALOG_SAFETY_CEILING`) replace the prior silent `models[:512]` truncation; a ceiling breach raises `invalid_response` instead of serving a partial catalog. Since 2026-09-30 one row whose schema or price fails is dropped alone and counted in a warning; the body bounds, duplicate ids, a body with no usable row and a refresh dropping more than max(5, a tenth) of eligible rows still fail closed, and `prepare_run` refuses a dropped row as unavailable, so no unpriced route reaches the spend check. `GET /agents/openrouter/models` (`services/api/src/ge_api/routers/agents.py`) paginates the retained snapshot with a server-clamped `limit`. |

## Threat register

Likelihood and impact use a 1–5 ordinal scale. Score is their product: Low
1–4, Medium 5–9, High 10–14, Critical 15–25. These are conservative current
residual estimates after confirmed Implemented controls only; an unverified
Documented control or future Required control does not reduce a score. Scores
prioritize review and do not prove exploitability. `Review by` is intentionally
short for open Critical and High items.

| ID | Category | Scenario and impact | Existing treatment | L | I | Score | Disposition / owner / review by |
|---|---|---|---|---:|---:|---:|---|
| TM-01 | Spoofing / privilege | A remotely reachable deployment trusts `X-Dev-User` or a guessable key, allowing admin impersonation and total tenant compromise. | Implemented: RS256 OIDC verification against a pinned issuer/audience, and durable salted-hash API keys layered only onto the OIDC provider (ticket 402); `dev_header` is refused when `environment_name` is set to anything but `local`, a label that defaults to `local` and is not tied to the bind address; the browser bridge no longer sends the header (403). | 2 | 5 | 10 High | **Verify before hosted use, and Required**: bind the `dev_header` backend to loopback or the request peer rather than a label; a successful real WorkOS sign-in, a key-issuance/revocation drill against a live deployment, and TM-24's deployment-provenance controls remain unconfirmed. Owner: Identity. Review by 2026-10-17. |
| TM-02 | Authorization / elevation | A valid user substitutes a task, job, group, credential, endpoint, artifact, or dataset ID belonging to another user. | Principal/capability dependencies and owner-scoped service queries exist on reviewed paths. | 3 | 5 | 15 Critical | **Mitigate**: centralized authorization policy plus negative cross-tenant tests for every read/mutation/stream/download. Owner: API. Review by 2026-10-17. |
| TM-03 | Information disclosure | BYOK material is read from local plaintext storage (file backend) or an unsealed copy, copied into the wrong phase, returned in an error or telemetry capture, or retained after revocation. | Opaque refs, private modes, atomic deletion, scoped materialization, scrubbers, and Restless's default name-based redaction. The hosted store is KMS envelope encryption; vendor-side deletion evidence is absent. | 3 | 5 | 15 Critical | **Mitigate**: per-role grants on the KMS key and vault bucket, TTL, verified local and telemetry-provider deletion, exact-secret leak tests including Restless capture. Owner: Credentials. Review by 2026-10-17. |
| TM-04 | Credential lifecycle | Concurrent refresh/revoke/run operations reuse an expired token, overwrite a newer refresh token, or leave a job with revoked material. | Credential health and revocation state are modeled; complete refresh serialization is not assumed. | 4 | 4 | 16 Critical | **Mitigate**: single-flight refresh, compare-and-swap token generation, provider-aware expiry, revoke fan-out, and audit events. Owner: Credentials. Review by 2026-10-17. |
| TM-05 | Prompt injection / excessive agency | A task, webpage, MCP response, document, or tool output instructs an agent to exfiltrate credentials, attack infrastructure, or corrupt results. | Sandboxed execution and credential scoping are intended; external content is inherently untrusted. The agent phase's gateway key can still reach the judge alias (TM-26). | 5 | 5 | 25 Critical | **Mitigate continuously**: least-privilege tools/network, no grader secrets, explicit egress policy, hostile fixtures, and phase isolation. Owner: Runtime. Review by 2026-10-17. |
| TM-06 | Tampering / reward hacking | The agent reads hidden tests/gold answers, alters verifier code, or forges a score/evidence record. | Two-phase design, CAS digests, evidence binding/HMAC, clean grader design; the GCP Batch lane runs the agent and the grader on fresh VMs, and so does the EC2 lane for a separate-verifier task, whose evidence plugin proves the agent VM terminated (`ec2_session_probe`) before it rotates the verifier scope; the runner contract digest refuses a lagging labelled image, not an unlabelled one (TM-17); role channels and the contributed-container boundary keep the GCP judge credential out of the agent phase (TM-27). | 4 | 5 | 20 Critical | **Mitigate and prove**: deployment-level isolation tests, attested image identity, negative forged-evidence tests, and no same-VM production fallback. Owner: Evaluation integrity. Review by 2026-10-17. |
| TM-07 | Improper output handling | Agent/model-controlled Markdown, JSON, filenames, logs, URLs, or terminal sequences trigger XSS, command injection, unsafe downloads, log deception, or parser confusion. | Schema validation, download-name sanitization, bounded/scrubbed stream paths exist; the console renders transcripts under per-step, per-transcript and per-result budgets with linear-time grouping (414 layer 4, seven Codex rounds). | 3 | 4 | 12 High | **Mitigate**: context-aware escaping, inert rendering, strict schemas, no shell interpolation, control-character stripping, adversarial UI/API tests. Owner: Web/API. Review by 2026-10-17. |
| TM-08 | Artifact traversal / resource exhaustion | A crafted task/archive uses traversal, symlinks, device files, decompression bombs, huge counts, or race swaps to escape materialization or exhaust disk/memory. | Path identity checks, symlink refusal, tar data filters, digest verification, some count/size bounds; live transcript files and relay objects are read under fixed byte and count caps. | 3 | 5 | 15 Critical | **Mitigate**: uniform extraction policy, compressed/uncompressed quotas, filesystem quotas, fuzzing, TOCTOU tests. Owner: Storage/runtime. Review by 2026-10-17. |
| TM-09 | SSRF / lateral movement | A user endpoint or provider base URL reaches metadata services, loopback, private networks, or a rebinding target. | Self-hosted public route validates HTTPS/public IP, pins the discovery probe, and refuses redirects; relay is preferred. The LiteLLM serving path can re-resolve the hostname and therefore still requires gateway-host egress enforcement or a pinned-IP transport. | 3 | 5 | 15 Critical | **Mitigate continuously**: apply one egress dialer to every user-influenced URL and test IPv4/IPv6, DNS rebinding, redirects, and proxy env. Owner: Gateway. Review by 2026-10-17. |
| TM-10 | Route/credential confusion | Model aliases or harness rules bind the wrong provider, credential owner, protocol, or upstream model, leaking a key or invalidating evaluation identity. | Typed provider/credential models, capability catalog, retained route proofs, model aliases; the resolved gateway channel is frozen into the job at submit (233b, PR 291). A fresh run's single key may call the judge alias through `extra_models` (TM-26). | 4 | 4 | 16 Critical | **Mitigate**: immutable per-run route snapshot, exact upstream identity evidence, deny ambiguous aliases, cross-tenant/provider mutation tests. Owner: Gateway. Review by 2026-10-17. |
| TM-11 | Sensitive data egress | Private tasks, trajectories, hidden rubrics, personal data, or captured HTTP traffic are sent to an unsuitable model or telemetry provider or retained against policy. | Model-provider selection is explicit. Restless applies default name-based redaction, but no repository-owned route/field allowlist or approved vendor retention, deletion, access, or residency policy was confirmed. | 4 | 5 | 20 Critical | **Mitigate**: classify payloads, fail closed when unclassified, publish provider/retention/residency policy, minimize prompts and telemetry, record route disclosure, and keep hosted Restless upload disabled until its access and data-lifecycle policy is approved and verified. Owner: Security/product. Review by 2026-10-17. |
| TM-12 | Result-state confusion | Transport/infra failure produces a syntactically complete trial, zero reward, or green lineage and is counted as scored success. | Evidence validation and staged status models exist, but acceptance testing has observed misleading states. Since 445 results live in the bucket and database and every failed run is retryable with a named reason; an absent trajectory ends a stream complete, never scored. | 4 | 5 | 20 Critical | **Mitigate**: require meaningful agent output plus verifier authority; separate infra failure, agent failure, void, unscored, and scored; invariant tests from artifact to UI. Owner: Evaluation integrity. Review by 2026-10-17. |
| TM-13 | Repudiation / audit gaps | A privileged action, credential use, run, cancellation, retry, model route, or evidence replacement cannot be attributed to actor and immutable request identity. | Jobs and evidence carry identifiers; comprehensive immutable audit coverage is not assumed. | 3 | 4 | 12 High | **Mitigate**: append-only audit schema with principal, tenant, request/idempotency key, route snapshot, before/after, and outcome. Owner: Platform. Review by 2026-10-01. |
| TM-14 | Unbounded consumption / cost abuse | A user launches large fan-out, pass@N, recursive retries, expensive models, or orphaned VMs/reservations and consumes provider/cloud budget. | Concurrency settings, retry policies, cancellation, route budgets, and capacity logic exist; registered credentials per user are capped (424), subscription routes carry a user-set concurrency cap (429), gateway launch retries are bounded and backed off (418). | 4 | 4 | 16 Critical | **Mitigate**: tenant quotas, preflight cost ceiling, atomic budget reservation, global/tenant concurrency, retry budgets, hard deadlines, orphan sweeper. Owner: Platform/FinOps. Review by 2026-10-17. |
| TM-15 | Denial of service | Oversized requests, catalogs, streams, task sets, object listings, or slow external services exhaust API workers, DB pools, sockets, or browser memory. | Some pagination, size limits, asynchronous workflows, and bounded streams exist; relay objects, transcript files and the job-log stream are read under fixed per-request bounds, and the console mounts a bounded row count. Not bounded: concurrent relay-backed streams per viewer or job, and the console's conversion work before its row cap. | 4 | 4 | 16 Critical | **Mitigate**: admission limits before I/O, timeouts/circuit breakers, backpressure, pagination caps, per-tenant rate limits, load tests. Owner: Platform. Review by 2026-10-17. |
| TM-16 | Cloud control drift | A Batch job is queued/stalled/cancelled remotely while GE says running; fallback/reservation cleanup fails and resources continue billing. | Multi-region/capacity/cancellation lifecycle code and reconciliation exist on GCP; a gcpbatch job holds on the image publish it started instead of failing (422). | 4 | 4 | 16 Critical | **Mitigate**: remote state is authoritative, bounded reconciliation lag, terminal error propagation, kill-all operator control, orphan inventory and alert. Owner: Batch runtime. Review by 2026-10-17. |
| TM-17 | Supply-chain compromise | A new PyPI/npm package, GitHub Action, Harbor release, converter, harness, plugin, or OCI image is malicious or replaced after review. | Exact direct pins, 14-day cooldown, pinned Git SHAs, selected image digests/checksums; runner images carry a contract digest and Harbor pin compared at readiness (233c, 426) and provenance labels (233a); Harbor wheels are reviewed before adoption (285); antigravity-cli installs only a pinned GitHub release checked against its recorded sha256, and the runner admits that digests value only as sha256 entries for the row's platforms (2026-10-02). An image missing a contract label is not refused. | 4 | 5 | 20 Critical | **Mitigate continuously, and Required**: refuse a runner image that carries no contract labels; lockfile and transitive review, immutable action/image digests, provenance/signature verification, SBOM, vulnerability response, controlled exceptions. Owner: Build/security. Review by 2026-10-17. |
| TM-18 | Poisoned benchmark/converter | Imported content changes task intent, embeds hostile apps/tools, leaks data, or maps one source identity to deceptive output. | Conversion/import seam, schema/digest checks, private-app ringfence, promotion gate are documented. | 4 | 5 | 20 Critical | **Mitigate**: isolate conversion, no production DB write, signed admission receipt, human review for executable content, provenance and differential re-ingest tests. Owner: Dataset platform. Review by 2026-10-17. |
| TM-19 | CAS tampering/replay | An attacker deletes an object, serves bytes under the wrong digest, swaps a manifest, or replays valid evidence for another job/task/model. | SHA-256 addressing, immutable writes, identity-bound evidence and replay checks; since 445 the bucket and database are the record and a batch job's local tree is a discardable ingest slice. | 2 | 5 | 10 High | **Mitigate**: bucket IAM/versioning/retention, conditional creates, restore drills, bind every receipt to tenant/job/task/model/image. Owner: Storage. Review by 2026-10-01. |
| TM-20 | Image/sandbox escape | A malicious task or harness escapes a container/VM, attacks the daemon, host, adjacent jobs, or cloud metadata/control plane. | Containers locally and separate Batch VMs remotely on GCP; digest-pinned runner is configurable. | 3 | 5 | 15 Critical | **Mitigate**: rootless/least-privilege runtime, no host socket, restricted syscalls/caps, network policy, one workload identity/job, patched base images, escape tests. Owner: Runtime. Review by 2026-10-17. |
| TM-21 | Availability/data loss | Database, CAS, secret store, Temporal, or relay loss makes runs unrecoverable or leaves metadata pointing to absent authority data. | CAS/content identity and durable workflow designs exist. A disposable PostgreSQL 18 copy and snapshot rollback are proven; dedicated Cloud SQL backups/PITR are declared but not deployed or restore-proven. | 3 | 5 | 15 Critical | **Mitigate**: backup/restore objectives and drills, reconciliation, multi-zone production services, fail-closed missing authority data. Owner: Reliability. Review by 2026-10-01. |
| TM-22 | Monitoring blind spot | Secrets leak or jobs fail/spend while logs or Restless captures omit transitions, uploads fail, telemetry is accessed improperly, metrics disagree, or alerts observe only database intent rather than external state. | Structured service logs and several reconciliation paths exist; Restless adds request IDs and sanitized request/response capture but is best-effort and external. | 4 | 4 | 16 Critical | **Mitigate**: end-to-end correlation IDs, external-state metrics, secret-safe logs and telemetry, upload-health signals, least-privilege telemetry access, stuck/cost/orphan alerts, synthetic security probes, and independent authoritative audit/reconciliation. Owner: Observability. Review by 2026-10-17. |
| TM-23 | Admin misuse/error | An admin bypass, bulk delete, catalog promotion, retry, kill, or credential operation affects the wrong tenant or irreversibly destroys evidence. | Admin role/capabilities and some idempotent deletion semantics exist. | 2 | 5 | 10 High | **Mitigate**: narrow capabilities, scoped previews, step-up auth for destructive actions, recoverable operations, audit, dual control where warranted. Owner: Product/security. Review by 2026-10-01. |
| TM-25 | Tampering / denial of service (live relay) | A compromised agent VM writes its phase prefix: thousands of trial names in the index, oversized or endless batch objects, a huge log tail, or a replay of step 1, and every viewer's trial-stream poll and job-log read makes the shared API fetch it; enough viewers or streams on one hostile job tie up API workers and bucket reads for every tenant. | Implemented per read: per-object caps, at most 64 batches and 32 MiB per trial per read, bounded discovery, a read that stops at an unreadable batch, one read never splicing two executions, VM-side scrubbing from the VM's own secret payload, the prefix scoped to the job phase and deleted with its scratch (`packages/ge-core/src/ge_core/live_relay.py`, `packages/ge-core/tests/test_live_relay.py`). Absent: a cap on concurrent relay-backed streams per viewer or job and a per-job bucket read rate. | 3 | 3 | 9 Medium | **Mitigate**: admit relay-backed streams under a per-viewer and per-job concurrency cap and a poll interval the server owns; alert on repeated budget exhaustion for one job. Owner: API. Review by 2026-10-17. |
| TM-26 | Route/credential confusion (phase) | A fresh run mints one gateway key whose `extra_models` include the judge's alias, and the agent VM holds it; an agent that finds the key and guesses the alias can call the judge model to help solve the task, inflating a weaker model's score and booking spend to the wrong model. The rubric never leaves the grader VM, and the job budget still caps spend. | A regrade already receives a judge-only key (445, `_regrade_judge_route` in `services/api/src/ge_api/services/jobs.py`); a fresh run does not (ticket 447). Compatibility shield: Implemented; live ingest and bounded backfill leave a fresh run with a distinct shared-key judge model out of evaluation-configuration digests, while grader-only regrades and same-model routes remain eligible (`evaluation_config.py`, `results.py`, `evaluation_config_backfill.py`). | 2 | 3 | 6 Medium | **Mitigate**: ticket 447, two keys per job each delivered only to its own phase; held for the principal because `job_gateway_routes.job_id` is the primary key and the budget lives on the key. Keep the compatibility shield until phase-key isolation is attested. Owner: Gateway. Review by 2026-10-17. |
| TM-27 | Information disclosure (phase separation) | On the GCP lane one trusted runner receives a per-job `SecretPayload` containing both roles. A compromised runner can therefore read both; contributed agent code must not cross the container boundary to reach the runner environment, metadata identity, or Docker host. | Implemented: `LocalHarborRunner._credential_channels` injects disjoint agent and verifier environments; the GCP metadata guard blocks bridged containers; task Compose refuses host namespaces, privileges, capabilities, devices, and host paths including the Docker socket. Tests cover role-channel projection, metadata isolation, and host-control refusal. Evaluation backfill keeps GCP runs submitted before the 2026-09-22 isolation boundary unresolved. | 1 | 4 | 4 Low | **Monitor and harden**: retain the container-boundary tests and consider one GCP secret per phase as defense in depth. Owner: Runtime. Review by 2026-12-18. |
| TM-24 | Dependency/control bypass | A review or local hook is bypassed, tests are scoped incorrectly, generated artifacts drift, or a documented mitigation is not present in the deployed revision. | Pull-request review, impacted-surface checks, OKF validation, dependency policy. | 3 | 4 | 12 High | **Mitigate**: protected required CI on canonical commit, deployment provenance, control tests, exception ledger with expiry. Owner: Engineering. Review by 2026-10-17. |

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
- Agent-produced artifacts cross into a fresh grader only through the declared,
  bounded, digest-verified allowlist.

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
  releases observe the automated 14-day cooldown unless a time-bounded,
  reviewed exception names the evidence and approver.
- Executed actions, CLIs, converters, harnesses, and images are immutable by
  commit or digest. Release artifacts carry verifiable source/build provenance.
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
the `Settings.dev_header_is_local_only` validator that refuses the backend when
`environment_name` is set to anything but `local` (a label, not a bind check:
it defaults to `local`), and the header's removal from the browser bridge
(403); owner — Identity; approver — repository principal; expiry — October 17,
2026 (renewed at the 2026-09-19 review from its lapsed September 17 date by
the principal's merge of that review, shortened from 90 days because the
loopback guard TM-01 now requires is not yet in place). It is not accepted for
a LAN-exposed, preview, staging, production, or other shared deployment.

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

A picked harness CLI release reaches Harbor installers that splice it into shell commands unquoted (13 of the 15 installers that honor a version). The API admits only releases present in the synced catalog, and the runner re-checks each against its release row's anchored shape and the character set `[A-Za-z0-9._+-]` before Harbor sees it; a row whose shape matches a shell probe is refused at construction. See [Harness release catalog](harness-release-catalog.md).

## Invite-only hosting surfaces (2026-09-25)

- **Anonymous reads (closed at the site, 2026-09-30).** The API still answers a request with no credential for the dataset list, facets, detail and leaderboard and runs of completed, graded benchmark tasks, and an invalid credential is 401. The web bridge, the only internet path to the API (the tunnel reaches port 3000 alone), now answers every call without a session 401 and forwards nothing.
- **Dev role.** A dev has admin reach but not `is_owner`, so it cannot spend the platform keys outside `local`, invite, or change roles.
- **Hosted VM.** Only 80 and 443 are public; SSH is IAP with OS Login; friends' keys sit in the file vault on a snapshotted data disk.

Every app page and bridged call needs a WorkOS session, so no API route, `/docs`, `/openapi.json` and `/health/ready` included, is reachable anonymously through the site.


## Runner contract foundation (2026-10-02)

The recipe ingredient covers executable runner inputs, including provider entrypoints and parser directives, while ignoring catalog-only edits and ordinary comments. This foundation prepares the ingredient and provenance fixtures; the worker and image contract formulas retain their previous inputs until automatic preparation is enabled. Hosted workers read the baked descriptor and reject an invalid or missing contract.

Each completed fresh registry probe seeds the mutable tag cache, including overlapping probes that return different digests. Explicit cache invalidation prevents earlier probes from repopulating it; a fresh completion also prevents older ordinary lookups from overwriting its digest.
