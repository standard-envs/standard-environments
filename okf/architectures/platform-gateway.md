---
type: architecture
title: "Platform Gateway Architecture"
description: "How the budgeted LiteLLM gateway separates its IAM-only control plane from the public inference facade used by execution lanes."
resource: "packages/ge-core/src/ge_core/config.py"
tags:
  - architecture
  - litellm
  - model-gateway
  - gcp-batch
  - cloud-run
  - metering
  - lanes
timestamp: "2026-12-22"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - resource: "packages/ge-core/src/ge_core/adapters/cheaperinference_sync.py"
  - resource: "packages/ge-core/src/ge_core/adapters/cheaperinference_sync_cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_sync.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_sync_cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/openrouter_sync.py"
  - resource: "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/models/platform_gateway_providers.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - resource: "packages/ge-core/src/ge_core/models/credential.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
  - resource: "packages/ge-core/src/ge_core/ports/gateway_route.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/models/model_shapes.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/models/provider_upstreams.py"
  - resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - resource: "packages/ge-core/src/ge_core/benchmark_agents/model.py"
  - resource: "services/api/src/ge_api/services/gateway_login_models.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - resource: "services/api/src/ge_api/services/platform_catalogs.py"
  - resource: "services/api/src/ge_api/db/tables/platform_catalogs.py"
  - resource: "services/api/src/ge_api/db/gateway_routes_sql.py"
  - resource: "services/api/migrations/versions/20260922_460_deepseek_provider.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - resource: "infra/litellm/gcp/main.tf"
  - resource: "infra/litellm/config.yaml"
  - resource: "infra/litellm/callbacks/ge_callbacks.py"
  - resource: "infra/litellm/callbacks/ge_call_records.py"
  - resource: "infra/litellm/gcp/call_records.tf"
  - resource: "infra/gcpbatch/main.tf"
  - resource: "services/api/src/ge_api/services/gateway_call_deletion.py"
  - resource: "services/worker/src/ge_worker/call_record_deletion.py"
  - resource: "services/api/migrations/versions/20261201_gateway_call_deletion.py"
  - resource: "services/api/src/ge_api/services/se_key_access.py"
  - resource: "services/api/src/ge_api/services/job_serving_providers.py"
  - resource: "services/api/src/ge_api/db/tables/ledger.py"
  - resource: "services/api/migrations/versions/20261107_job_serving_providers.py"
  - resource: "services/api/migrations/versions/20261114_serving_provider_calls_only.py"
  - resource: "services/api/migrations/versions/20261119_gateway_call_record_trace_fields.py"
  - resource: "services/api/migrations/versions/20261119_se_key_access_minted_at.py"
  - resource: "services/api/migrations/versions/20261211_gateway_call_records_live.py"
  - resource: "services/api/migrations/versions/20261212_gateway_call_ttft.py"
  - resource: "services/api/src/ge_api/db/tables/gateway_routes.py"
  - resource: "services/api/src/ge_api/services/gateway_ttft.py"
  - resource: "services/api/src/ge_api/services/gateway_calls.py"
  - resource: "services/api/src/ge_api/routers/gateway_calls.py"
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): sandbox.py adds TaskStorageUnreachable at admission's view entry; the submit-time gateway refusal row is unchanged."
    method: "Read the Submit row (resolve_sandbox, resolve_run_group_sandboxes, gcpbatch with an unreachable host): it refuses before storage is read, unchanged."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "Attestation only: gcpbatch grades a task Harbor cannot regrade in place (new job column, sandbox kwarg and handle schema 6) instead of refusing it. Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs, regrade, grader phase and schema heads; its body mentions regrades only for the judge-route gate on retries and regrades, which this change leaves alone. Not re-read otherwise."
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "Attestation only (in-app plugins, 2026-10-11): no text changes; fail_unstarted_launch also ends a plugin run's unfiled analysis."
    method: "Read the claim-table row naming fail_unstarted_launch; its refusal and reason are unchanged, the new call only touches plugin_run jobs. Searched for plugin and analysis otherwise. Not re-read otherwise."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T02:20:00Z"
    details: "Regrade route, symlinks, messages (2026-10-10): the spend-gate sentence names _regrade_source_judge_route, which refuses a non-owner a kept platform-billed judge."
    method: "Regrade route, symlinks, messages (2026-10-10): read that sentence against _regrade_source_judge_route in services/api/src/ge_api/services/jobs.py (platform_funded on the judge alias). The rest of the note was not re-read."
    status: pass
  - by: codex/skill2env-hosted-acceptance
    at: "2026-10-10T15:49:08.547979+00:00"
    method: "Attestation only: manifest.py adds the GE_BATCH_SECRET_VERSION environment-name constant; payload and PhaseManifest schemas are unchanged. Searched this note's body for secret, credential, manifest and environment variable, and read the matching passages. None names the Batch secret environment transport; source-build and gateway contracts are unchanged. No whole-note verification."
    status: pass
  - by: "claude/agent-compaction-switch"
    at: "2026-10-07T11:55:37Z"
    details: "Compaction switch (2026-10-07): per-agent compaction settings, sent only as each agent's own setting and never as a context size. Earlier: Self-hosted reasoning (2026-10-06): added to Self-hosted deployment sampling that the registration carries the reasoning value as the chat-template switch, and which entry defaults did not work. Earlier: Self-hosted names (2026-10-06): added the paragraph on a self-hosted model cost and reworded the platform_funded sentence. Earlier: Launch spend limit (2026-10-06): the virtual key's budget is the launch's own limit when stated, else the Settings number. Earlier: Own-key routes (2026-10-05, PR 737 review round 2): the registration paragraph adds the row lock against a concurrent sweep and the delete-then-write when a cache price went away. Earlier: Own-key routes (2026-10-05, PR 737 review): the sweep paragraph no longer says an activated run keeps the key it registered: a login's next run rewrites the shared entry and runs in flight finish on the new key and price; it adds that the sweep covers the current gateway only. Earlier: Own-key routes, review fixes (2026-10-05): the sweep paragraph adds entries of replaced keys and its in-use wait; a new paragraph says routes admitted under the per-job name are not carried over; three stale passages are corrected (the cache-rate sentence names the login's entry, the ingest alias-rewrite paragraph is removed, and a cancelled launch releases only the virtual key). Earlier: Own-key routes (2026-10-05): the user-funded section is rewritten. A job names the canonical model; the gateway keeps one entry per login and model; a run mints only a key whose aliases map sends the canonical model to that entry; release deletes no entry; revoked logins are swept. The per-job transient registration and the ingest alias mapping are gone. Earlier: Key-funded gateway name (2026-10-05): the user-funded route paragraph names the alias, where it is made and that the runner takes it only for its own job. Earlier: Management call failures (2026-10-05, PR 730 review): one _gateway_text helper drops the gateway's text whenever a sent value survives scrubbing, with no length cutoff, for both the error detail and the saved warning. Earlier: Management call failures (2026-10-05, PR 730 review): saved-not-live acceptance is limited to self-hosted refresh registrations; per-job BYOK routes still raise. Earlier: Management call failures (2026-10-05, review): the collateral reload-degraded variant is also accepted, and every saved-but-lagging answer is logged as a warning with the scrubbed gateway message. Earlier: Management call failures (2026-10-05): add_model accepts LiteLLM's reload-degraded 'saved to the database' 500 as registered. Earlier: Management call failures (2026-10-05, PR 729 review round 2): detail is dropped when a sent key too uniform for exact masking still appears. Earlier: Management call failures (2026-10-05, PR 729 review): detail now masks the master key and the request's credential-keyed strings by exact value before the shape rules, so an opaque self-hosted key the gateway echoes never reaches a log. Earlier: Management call failures (2026-10-05): new section; LiteLlmProxyError carries the gateway's response body as detail, scrubbed by ge_core.scrubber and capped at 300 characters, for logs only. Earlier: Self-hosted sampling (2026-10-04): new section on the sampling values a self-hosted deployment registration carries and how LiteLLM applies them."
    method: "Compaction switch (2026-10-07): read this note's compaction text against ge_core/harbor/compaction.py, the nine registry rows, jobs.py, local_runner.py, harbor_process.py and evaluation_config.py at this branch's head; the rest of the body was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read that paragraph against litellm_proxy.ModelRegistration.payload, sampling.gateway_defaults and reasoning_delivery.json in the probe folder; the rest of the note was not re-read. Earlier: Self-hosted names (2026-10-06): read both against results._gateway_metered_cost and platform_spend.py; test_a_self_hosted_run_is_stored_under_the_models_own_name_and_compares asserts the cost. The rest of the note was not re-read. Earlier: Launch spend limit (2026-10-06): read the key-minting paragraph against run_spend_cap_usd and its two callers; the rest of the note was not re-read. Earlier: Own-key routes (2026-10-05, PR 737 review round 2): read against ensure_login_model; test_registering_a_login_waits_for_a_sweep_holding_its_row and test_a_cache_price_that_went_away_recreates_the_login_entry fail on 1c166ead9 and pass here. LiteLLM keeping an omitted field on /model/update is the reviewer's reading of the 1.97.0 source and was not measured; delete-then-write is correct under either behaviour. Earlier: Own-key routes (2026-10-05, PR 737 review): read the paragraph against ensure_login_model and sweep_stale_login_models; test_a_replaced_key_leaves_the_gateway_once_no_run_uses_it covers the rewrite after a replaced key. Earlier: Own-key routes, review fixes (2026-10-05): read against sweep_stale_login_models, ensure_login_model, GatewayRouteRequest.__post_init__ and LocalHarborRunner._gateway_delivery; test_a_replaced_key_leaves_the_gateway_once_no_run_uses_it fails on the reviewed commit and passes here; test_a_job_cannot_name_a_gateway_entry_by_its_nickname passes; searched the body for transient, opaque alias and ge-ci. Earlier: Own-key routes (2026-10-05): read the rewritten section against _litellm_byok_intent, ensure_login_model, sweep_stale_login_models, LiteLlmRouteLifecycle.prepare/release and JobService._gateway_runtime; the measured claims are the local LiteLLM 1.97.0 probe records under .notes/plans/probes/2026-10-05-litellm-credential-routing; test_a_two_task_launch_on_the_submitters_own_key_is_accepted and test_the_runner_accepts_the_model_an_own_key_launch_stores fail on main and pass here. Earlier: Key-funded gateway name (2026-10-05): read that sentence against model_shapes.job_deployment_alias, jobs.py and LocalHarborRunner._gateway_delivery; test_the_runner_accepts_the_route_a_key_funded_launch_stores red then green for DeepSeek and CheaperInference. Earlier: Read _gateway_text and its two callers in _request; test_a_saved_answer_never_logs_a_key_scrub_could_not_mask red then green; test_a_key_too_uniform_to_mask_drops_the_detail still green. Earlier: Read add_model's refresh = isinstance(registration, ModelRegistration) and LiteLlmRouteLifecycle.prepare; test_a_byok_route_saved_but_not_live_still_fails red then green. Earlier: Read against _request's saved branch and LiteLLM raise_if_reload_degraded_serving's collateral clause; test_a_reload_that_dropped_other_models_is_accepted_but_warned red then green. Earlier: Read against LiteLLM 1.97.0 model_management_endpoints.raise_if_reload_degraded_serving and clear_cache (deletes every DB deployment, then re-adds) and litellm_proxy._is_saved_not_live_response; test_an_update_saved_before_the_pod_reloads_counts_as_registered red then green. Earlier: Read against litellm_proxy._request; test_a_key_too_uniform_to_mask_drops_the_detail red then green. Earlier: Read against litellm_proxy._request and _secret_values; test_an_opaque_upstream_key_the_gateway_echoes_never_reaches_detail red then green; scrub leaves a short non-credential value such as 'none' untouched. Earlier: Read against litellm_proxy._request and LiteLlmProxyError; test_an_http_failure_carries_the_gateways_reason_scrubbed red then green (an echoed sk- key is redacted from detail and message). Earlier: Self-hosted sampling (2026-10-04): read against adapters/litellm_proxy.py ModelRegistration.payload and add_model, and the recorded gateway probes u8_gateway_results.json and u9_model_update_clears.json. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Local Docker public digests (2026-10-02): attestation only: re-read the submit-refusal table row and source-build sections against sandbox.py; only Docker-lane image admission changed, no gateway code or runtime origin. Earlier: Runner trust layer: read runner publication settings and its separate Temporal queue against config.py; preserved the current gateway and keyless credential boundary. Source inspection only. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: OKF sweep (2026-10-02): read the two-addresses, deployment and Terraform-root passages and the CheaperInference sync paragraph against infra/litellm/gcp/main.tf, variables.tf, outputs.tf, infra/litellm/sync_cheaperinference.py and ge_core/adapters/cheaperinference_sync.py. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; no gateway, provider registry or HTTP catalog claim moves."
    status: pass
stale_after: "2027-09-03"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
  - "okf/runbooks/prompt-cache-probe.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
implements:
  - "okf/adrs/adr-0007-platform-gateway-on-cloud-run.md"
covers:
  - "packages/ge-core/src/ge_core/ports/model_gateway.py"
  - "packages/ge-core/src/ge_core/ports/gateway_route.py"
  - "packages/ge-core/src/ge_core/ports/meter.py"
  - "packages/ge-core/src/ge_core/adapters/litellm*.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_sync.py"
  - "packages/ge-core/src/ge_core/models/model_*.py"
  - "infra/litellm/gcp/**"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/migrations/versions/20261206_gateway_key_runs.py"
  - "services/worker/src/ge_worker/gateway_key_runs.py"
  - "packages/ge-core/src/ge_core/gateway_key_runs.py"
  - "services/worker/src/ge_worker/call_record_backfill.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
---

# Platform Gateway Architecture

The platform gateway is a LiteLLM proxy that turns operator upstream provider
credentials (OpenRouter, CheaperInference and DeepSeek today, plus self-hosted servers through the relay) into one
virtual key per job. A job's key lives 16 days (`VirtualKeyRequest.duration`,
2026-10-29; it was 24 h and a 20 h task plus its queue wait reached it): Batch queues a job up
to 2 days and runs it up to 14, and the job's own release step revokes the key when it ends (the
terminal sweep still runs until the follow-up removes it). This document is about
the addresses: who dials the gateway, from where, and what happens when a lane cannot.

## Direct policy admission

The twelve maintained direct policies declare an OpenAI-compatible gateway
channel and the `scoped_model_kwargs` routing symbol. Registry refresh parses
their declared source closure to confirm that the policy calls that symbol;
the source identity also includes the binding's admission blocker. Cold
admission imports run against LiteLLM's local cost map so catalog construction
cannot trigger a remote refresh. The retained ledger contains fourteen real-run
records bound to the current hashes of all twelve policies. Their roster rows
map to the caller's OpenRouter API-key credential, which is then selected for
job submission through the ordinary gateway path.

## CLI API proxy credentials (STA-852)

Each user saves an HTTPS base and a key for one provider in Settings.
The vault keeps a secret reference and a separate list of model IDs for that login.
Save, replacement and manual refresh read `/v1/models`. When the versioned
response omits owners, discovery requests the plain list on the same checked
address or private socket. It matches IDs exactly and keeps visibility and
capabilities from the versioned list. If the plain request fails, the
versioned list still supplies its own owners and capabilities. A known `owned_by` wins over the
model family. For example, a Claude ID owned by Antigravity appears on
the Antigravity proxy alone. Unknown or missing owners use the registered
family prefixes. Both formats exclude known media endpoints. A refresh that follows a
new secret reference stops before sending it to the old destination. A saved
listing must still match the version of the owner's Tailscale key used for
discovery. Omitting the network on a key rotation retains the link. Explicit
null clears it. For a public proxy
the API checks every resolved address.
A CLI API proxy has no LiteLLM registration, saved-key sync, named gateway
address or virtual key. On 2026-12-14 production had no job or plugin
gateway routes for proxy credentials, so removing the old forwarder needed no drain.
The worker gives each CLI its endpoint and key through
its existing provider settings. The CLI sends the model ID and selected effort
to the public proxy directly. The proxy controls what the client key can do.
The credentials guide advises using a
dedicated key for trusted runners and tasks because the runner receives it.

For a linked network the CLI posts to
`/api/cli-proxy/<credential_id>/v1/<operation>` on the public HTTPS origin
(`GE_WORKER_TASK_QA_API_URL` or `GE_API_WEB_ORIGIN`). The web route forwards the
request to the API without cookies. The bridge shutdown closer (`withShutdownClose`)
covers this proxy and every other proxied response: on `SIGTERM` or a body starting
after shutdown began, SSE closes cleanly and non-SSE errors, so `server.close()` drains
without making a truncated transfer look complete.
The API verifies a signed grant against
the current proxy secret, vault reference, URL, credential ID and network ID.
The worker signs a separate grant for each selected agent model. The private
channel uses the harness and model together to match a grant to a trial.
A refresh leaves the models selected for a running role unchanged. An agent or CLI judge with
no explicit model uses the saved list. A task-default proxy judge gets only the rubric model. The task workflow, analysis or chat generation must
still be active. External review orders expire after the workflows' 60 minutes.
Before opening the socket the API spools each request to an anonymous temporary
file. The control-plane image puts these files on the container's private
`/dev/shm` so uploads cannot fill `/run/ge`. A full upload volume returns 507
before the API contacts the peer. The API reads one top-level `model` field through a read-only mapping.
Duplicate or mixed-case spellings are ambiguous across peers. After the
upload it reloads the credential and key, then checks the grant, launch and
requested model again before connecting. It replays the original bytes in
chunks as plain JSON and streams the response. The one change it makes is to
[a model name sent without its level](../adrs/adr-0040-cli-api-proxy.md#a-model-name-sent-without-its-level-2026-12-24-sta-1563). The peer receives no caller
content encoding or charset that could change which model it reads.
The request closes the file as soon as it sends the last chunk, or on interruption.
The API asks for an uncompressed reply and streams raw bytes. If the peer
returns a compressed body, the API closes the connection and returns 502.
The API reads the current network key after checking the grant. It substitutes the stored client key for the private hop.
`ge-tailnet` joins an ephemeral userspace node with in-memory state, selects
the advertised peer by its full DNS name and bridges TLS bytes over a private
Unix socket. A disconnect during the dial cancels it. The web and API handlers preserve
repeated query parameters and close their upstream connections even if the
caller disconnects before receiving headers. Messages requests on the private
relay use the stored client key in `x-api-key`. Socket reuse requires the same link, auth key, peer and port.
Concurrent CLI streams to that socket share a single HTTPX connection pool.
Each request keeps its own headers and cookies. The last lease closes the pool.
The last stream releases its lease and an idle node disconnects after a minute.
The same helper tries a workflow's team database before it is saved (STA-1431,
`peer_database` in `services/api/src/ge_api/services/tailnets.py`), on a node of its own
that leaves as soon as the try is over. It prints `join` if the key opened no network and
`peer` if the network shows no such machine.
[ADR-0040](../adrs/adr-0040-cli-api-proxy.md) covers the boundary.

The worker prepares a separate `kind="team"` grant for each proxy seat
(`ProxyUse.team_seat`) and the proxy judge (`ProxyUse.team_judge`).
Both private tailnet and public HTTPS proxy keys stay behind
`/api/cli-proxy/<credential_id>`. A lane sets `supports_team_harness` when the release carries the team package ([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)).
Public proxy rows reject tokens not claiming `kind="team"` before
reading the secret store; public team hops resolve via `public_address`, refuse
non-public or mixed DNS answers, and pin the checked IP with `Host` and TLS SNI
(`public_transport`). Each request is checked before and after upload against
the active non-cancelled job, `workflow_run_id`, owner, credential revision,
`JobSeatCredential.binding` or `JobCredential(JUDGE)` plus `JobEnv`, exact
model slug (with no empty-list fallback or prefix stripping), trailing
non-whitespace body bytes, credential-bearing query parameters (`key`,
`api_key`, `access_token`), and the signed protocol's allowed paths, including
the explicit native Gemini route
`/api/cli-proxy/<credential_id>/v1beta/models/<model>:<action>`
(`generateContent`, `streamGenerateContent`, `countTokens`, forwarding
`x-goog-api-key` and allowing only the `alt` query parameter). Ordinary
non-team callers keep their existing direct-public and private-tailnet behavior.
On a private network their keys also work on that Gemini route, for the models they
already open. The key of a package's own `start.sh` run (`kind="start_sh"`) opens any
model the proxy serves while the run is running, and `GET /v1/models`, which no other key
may call ([ADR-0040](../adrs/adr-0040-cli-api-proxy.md#the-key-of-a-startsh-run-and-geminis-own-path-2026-12-24-sta-1585)).

## Two addresses, one gateway

| Address | Who dials it | Setting |
| --- | --- | --- |
| Control plane | API (harness admission, endpoint registration) and worker (mint, read, revoke keys) | `GE_METER__LITELLM_BASE_URL` + `GE_METER__LITELLM_MASTER_KEY` |
| Runtime | The agent and judge processes inside the sandbox | `GE_METER__LITELLM_RUNTIME_BASE_URL`, per lane `GE_METER__LITELLM_RUNTIME_BASE_URLS` |

Explicit runtime addresses are bare http(s) origins; without one, the runtime
uses the management address, including its path. Management uses HTTPS outside
loopback. Management, runtime, per-lane, retired and public URLs reject userinfo
without echoing the address in the error. A deployment that previously used
userinfo must re-queue routes created or minted under that URL after correcting
it; the old gateway identity no longer matches. Terraform sets the production
address from the Cloud Run service URI; production state was not read.
In Cloud Run they are different origins. The management origin requires an
audience-bound IAM token in `X-Serverless-Authorization` plus the LiteLLM
master key in `Authorization`; `management_invoker_members` names who may mint that
token, and it includes the GE runtime account the main VM runs as. The public runtime facade has no secrets or
database access and forwards only explicit inference routes, preserving the
job virtual key in `Authorization`. Its Cloud Run service disables the platform
invoker IAM check because organization policy made an `allUsers` binding alone
insufficient for public reachability. They can be the same only locally: the laptop
reaches it at `127.0.0.1:4000`, a Docker Desktop container at
`host.docker.internal:4000`, and a GCP Batch VM not at all.

The facade rejects percent-encoded `?` and `#` in raw paths before forwarding, as
well as encoded dots and backslashes. Encoded slashes remain accepted for model
lookups: the OpenAI Python client encodes the slash in `vendor/model`.

## The runtime address flows to the sandbox

```
MeterSettings.runtime_base_url_for(lane)        # registry lookup, default shared
  -> LiteLlmProxyClient.runtime(key)            # GatewayRuntime(key, base_url)
  -> JobService._gateway_runtime(job)           # swaps base_url to the lane's row
  -> JobSpec.gateway_runtime
     docker lane:   local_runner writes OPENAI_BASE_URL / ANTHROPIC_BASE_URL
     gcpbatch lane: SecretPayload.gateway_runtime -> Secret Manager -> VM runner
                    -> local_runner on the VM, same env contract
```

The VM runner rebuilds a docker-lane `JobSpec` from the payload, so the address
is used verbatim inside the VM. There is no translation step on the VM, which
is why the worker has to hand it a routable origin.

`GatewayRuntime` also carries `context_length` (2026-10-06): the worker sets it to the
route's frozen context length when `job_gateway_routes.compaction` is true (at least one
agent in the job has a frozen setting) and leaves it None otherwise, and `SecretPayload.gateway_runtime` carries it to the VM unchanged (a
payload from before the field loads with None). It is not part of the shared channel:
`as_env` and `agent_kwargs_for` do not read it. `LocalRunner._credential_channels` uses
it to fill each agent's own compaction setting, frozen in the job config as
`gateway_compaction`, and returns the values as `RoleCredentialChannel.per_agent`, keyed
by agent name. `ge_cli_core.harbor.supervisor._inject_channels` applies an entry's own env and kwargs
after the shared ones, to that entry only; an agent whose card is off has no frozen
setting and gets the shared values alone. A frozen setting of the wrong shape refuses the
launch. The docker and gcpbatch lanes share this path.

The blanks a setting's templates may name, from the context length C and the row's own
numbers: `{compact_at}` = N = floor(0.9 x C) (`COMPACT_FRACTION`, the one constant);
`{compact_window}` = N + `reserve`, for a setting the agent fires a fixed reserve below;
and, measured against the row's `assumed_window` (the window the agent assumes for a model
it does not know), `{compact_share}` = N / assumed, `{compact_percent}` = that share as a whole percent,
rounded down, and `{compact_free}` = assumed - N. No
blank is a context size: the launch never tells an agent one. `{base_url}` and
`{gateway_model}` are filled as in a channel. In a kwarg, a string that is exactly one
blank becomes the number; env values are text. A template that names any other blank is
refused when the row is built, and a row states the context lengths its setting lands on
(`least_context`, `most_context`); outside them nothing is frozen for that agent
(`ge_core/harbor/compaction.py`).

## The lane registry

`MeterSettings.litellm_runtime_base_urls` is a `dict[lane -> origin]`; a lane
without a row falls back to `litellm_runtime_base_url`. Environment form:

```
GE_METER__LITELLM_RUNTIME_BASE_URLS='{"gcpbatch":"https://<public-origin>"}'
```

One row per lane rather than a branch per lane (principal intuition 9). It
exists for the development topology, a laptop gateway plus a tunnel for the
gcpbatch lane, and is unnecessary when every lane uses the shared runtime facade.

Retired gateway entries retain their own `runtime_base_url` because their
virtual keys belong to the retired LiteLLM database. The worker applies lane
overrides only to routes owned by the current gateway; an omitted retired
runtime origin falls back to its management origin for legacy local topology.
Cloud runners still refuse an unreachable retired runtime address before launch.

## Reachability refusals

`MeterSettings.cloud_unreachable_host(lane)` returns the gateway host a cloud VM
on that lane could never dial, or `None`:

- `host.docker.internal`, `localhost`, any `*.localhost`
- loopback, link-local and unspecified IP literals (`127.0.0.1`, `::1`,
  `0.0.0.0`, `169.254.x`)
- everything else passes, including RFC 1918 addresses, because a gateway
  inside `ge-batch-vpc` is a valid shape

It is checked twice, and both refusals name the env key that fixes them:

| Where | Trigger | Outcome |
| --- | --- | --- |
| Submit (`resolve_sandbox`, `resolve_run_group_sandboxes`, `gateway="litellm"`) | gcpbatch selection with an unreachable host | `JobSubmissionRefused("gcpbatch refused at submit: gateway address … is not reachable from gcpbatch VMs; set GE_METER__LITELLM_RUNTIME_BASE_URLS for gcpbatch")` (the message names whichever cloud lane refused) |
| Claim (`JobService._gateway_runtime`, any non-docker lane) | same, before a key is minted | `GatewayUnreachableFromLane` → `fail_unstarted_launch(failure_reason="environment_configuration", failure_retryable=False)` |

The claim-time check exists because retries clone the source job's environment
and gateway route without passing through submit.

## Deployment (ADR-0007)

```
  agent and judge     +--------------------------------------+
  processes:          |  Cloud Run  ge-litellm-<env>-runtime |
  docker containers   |  public facade, no secrets,          |
  GCP Batch VMs       |  inference routes only               |
  (own address/NAT)   +------------------+-------------------+
  ------------------>                    | runtime SA holds run.invoker
                                         v
  API and worker      +-------------------------------+
  (IAM token +        |  Cloud Run  ge-litellm-<env>  |   Cloud SQL Postgres 16
  master key)         |  litellm-proxy v1.112.9       |-->  keys, budgets, spend,
  ------------------->|  min 1 instance, 2 GiB        |   registered models
                      |  /config/config.yaml (secret) |
                      |  LITELLM_MASTER_KEY, database URLs, provider API keys
                      |    from Secret Manager        |
                      +-------------------------------+
```

Agent and judge processes call only the public runtime facade; the API and worker
call the IAM-only management service.

Prisma uses the secret-backed `DATABASE_URL` with the Cloud SQL socket in `?host=`.
LiteLLM's index repair and request-log index build use `DIRECT_URL`, a separate secret
with that socket encoded in the URI authority, so their psycopg connections keep it.

The runtime facade scales to zero when idle (`runtime_min_instances`, 2026-11-10). When the
worker resolves a job's lane address (`_runtime_on_lane`) it starts one request for `/`
(not `/healthz`, which Cloud Run's front answers itself on a run.app address) to
the facade (`wake_gateway_at_launch`), so the facade is up while the VM boots; a wake-up that
fails is logged and never fails the launch. The management service keeps one instance:
LiteLLM takes about 60 s to start and the worker's control calls allow 10 s.

## Provider registry and database catalog

`platform_gateway_providers.py` owns the provider namespace, upstream OpenAI-
compatible origin, key environment name, and catalog path. OpenRouter retains
its wildcard route, with an `openrouter/anthropic/*` entry ahead of it that adds
cache markers (see Prompt caching). CheaperInference is represented by exact LiteLLM database
rows named `cheaperinference/<model>` whose upstream is `openai/<model>` at
`https://api.cheaperinference.com/v1`. The rows store
`os.environ/CI_API_KEY`, never the credential value. OpenRouter's exact rows
(`sync_openrouter_catalog`) are named `openrouter/<id>` with upstream
`openrouter/<id>` and `os.environ/OPENROUTER_API_KEY`. The static
`openrouter/anthropic/*` and `openrouter/*` wildcards stay as the fallback for
a model the sync has not registered yet. Every per-token price is
bounded to the route columns' scale (`PRICE_FRACTIONAL_DIGITS`, 18, in
`ports/model_gateway.py`): the provider began padding prices to 24 fractional
digits on 2026-09-23, which the per-million division pushed to 30 and the
`ModelPrice` validator refused, failing every scheduled sync (481). The bound is one
function, `bound_price` beside `PRICE_FRACTIONAL_DIGITS`, rounding up (`ROUND_CEILING`), and
both the CheaperInference and the OpenRouter adapters call it, so a stored price never
undercounts the quoted one and a paid model cannot round to free. The per-million
conversion moves the exponent exactly (no division), so the bound sees every quoted digit;
a quote too wide for the decimal context is refused as invalid.

`sync_cheaperinference_catalog` (`ge_core/adapters/cheaperinference_sync.py`, run
through the `infra/litellm/sync_cheaperinference.py` shim) validates the provider
catalog, upserts text chat models, and retires only stale rows tagged
`ge_platform_provider=cheaperinference`. Since 2026-12-24 a row is skipped only when its id is one no
gateway row can hold, or when it says it is another kind of model: another `type`, another
`endpoint` or `streaming: false`. A missing, blank or mistyped field says nothing. Any other row
whose schema or price fails, a currency other than USD included, is dropped alone, in the sync and
in a saved key's list, and one warning names it; before, one such row refused the whole list. The
sync keeps a dropped model's gateway row, whose price then expires 24 hours after its last check.
A row that names no model (it is not an object, or its `id` is missing, blank or not text) could
stand for any of them, so while a list holds one the sync still adds and updates rows but retires
none, and a warning names the rows it would have retired. That rule is in
`apply_platform_registrations`, so the OpenRouter and static-priced (DeepSeek) syncs follow it too.
A model whose id the gateway cannot name, such as one with capitals, is listed for a saved key and
left out of the sync; before, it failed the whole pass. A row with no price is dropped in the sync
and listed without one for a saved key. Two readable rows with one id, a bad pricing stamp or a list
with no usable model still refuse the whole body. CheaperInference's sync and listing no
longer refuse a catalog for its size: the 2 MiB, 200-model and 8192-row limits went
on 2026-10-31. No provider catalog list has a model-count or page-count bound. The job has no success after 2026-09-22. Its logs, kept 30 days, show
the pinned image failing on prices past 18 fractional digits until 2026-10-24, because
that image predates `bound_price` (0977a72d8), then on the 2 MiB cap. A parser fix
reaches this job only when `catalog_sync_image` moves. Both sync CLIs allow each gateway call
120 seconds (`SYNC_GATEWAY_TIMEOUT_SECONDS`), since a pass on 2026-11-23 failed on an unreachable
gateway while an instance was starting. LiteLLM 1.109.0 (live since 2026-12-01) drops token prices written
to `model_info` and serves and bills from `litellm_params`, so `upsert_platform_model`, which every
platform sync shares, writes the four token prices (input, output, cache read, cache write) to both and
checks them in the reply's `litellm_params`; the pricing stamps and the per-request fee stay in
`model_info`, where the reply is checked for them (STA-1500). Before that, a synced row lost its price and
was recreated on every pass: a model LiteLLM's own list prices showed that list's price, and any other was
refused as `invalid_response`. When the catalog quotes no cache read price for a model on LiteLLM's own list,
the row still serves that list's cache price, and cached tokens are billed at it. The API reads those tagged rows for
the gateway-proven roster; a provider-qualified model remains unambiguous at
job admission and is forwarded through the same per-job virtual key. A catalog
with no usable models fails before gateway writes so a transient empty response
cannot erase the retained roster. Display names use the model ID rather than
provider-authored labels, and the decoded response is rejected if any field
reflects the known operator key.
The judge picker (its stored rows, or `GET /judges/models`) lists these same tagged rows for a
gateway-billed judge row and, since ticket 441, never fetches the caller's
own account catalog for it. `judge_billed_by_platform_gateway`
(`model_providers.py`) is the one predicate for "the platform pays for this
judge", read by the picker and by job admission.

Every provider with a `PROVIDER_UPSTREAMS` row (Anthropic, OpenAI, OpenRouter, CheaperInference,
DeepSeek) also has a user-funded route (see Own-key routes for every upstream). An
authenticated user registers an API key in Stored Credentials; the credential-scoped
`/v1/models` response is normalized by the same bounded parser as the platform sync.
Admission freezes the selected canonical model, observed input/output/cache prices and
credential UUID on `job_gateway_routes`. The route's `model` is the canonical model
(`<harbor prefix>/<model>`), which is also the name in the job's Harbor config.
`deployment_alias` is the login's gateway entry, `login_deployment_alias(credential id,
upstream model)` in `model_shapes.py`; every job of that login and model shares it.

The gateway holds one lasting entry per login and model, named by that alias. It carries
the provider model, the row's `api_base`, the user's key and the admitted prices.
`ensure_login_model` (`services/api/src/ge_api/services/gateway_login_models.py`) writes
it from the worker's `_gateway_runtime` only when `gateway_login_models` has no row for
the alias, or the row's key reference, prices, base, gateway or `cache_markers` differ. The check runs
under an advisory lock on the alias, so two runs starting together write once, and reads
the row `FOR UPDATE`, so a sweep deleting the entry finishes first. When a cache price the
entry held is no longer admitted, the entry is deleted and written again, because a
gateway update keeps a field the new registration omits. Each run
then mints one virtual key (`LiteLlmRouteLifecycle.prepare`) with no LiteLLM `max_budget`:
the per-run spend limit that capped it was removed on 2026-11-06. For an own-key run, the key's `aliases` map sends the canonical model to the login's entry.
Its `models` list contains only that entry. Harbor gets only the virtual key, the gateway URL and the canonical model. When
neither a gateway judge (`_judge_on_agent_gateway`) nor `judge_gateway_runtime` is
configured, `LocalHarborRunner._credential_channels` keeps `spec.gateway_runtime` out
of `verifier_env` so no-judge and non-gateway-judge verifiers never receive the
agent's virtual key.

A run that names a gateway judge (self-hosted or CheaperInference) gets a second key for
its verifier (STA-101, TM-26). Submission stores that key's secret path in
`job_gateway_routes.judge_secret_ref`, named by the job's judge role (`role_route_id`, as
plugin role keys are). The agent's key then lists the agent's model alone. A route whose
judge is its own model, as a regrade's is, stores none. The worker mints the judge key
in the launch, right after the agent's in the same transaction, so behind the agent
mint's job-row lock and run check, with the judge alias as its only model
(`_launch_gateway_runtimes`, `_activate_judge_key`). A failed launch that minted only the
agent key drops its token (`_forget_agent_token_without_judge_key`), so the relaunch mints
both again under that lock. A route holding an agent token and no judge token, which no
worker produces any more, gets its judge key minted at its next launch without that
lock. It saves the token in `judge_token_id` and passes the key to
the verifier as `judge_gateway_runtime`. Ingest reads that key's logged spend, or an own-key
judge's route key's (below), and stores it in `jobs.judge_cost_usd`, never in the agent's
`cost_usd` (`_terminal_usage`, `_judge_cost_values`). The worker looks up an own-key judge
route only when the job has a JUDGE binding and no gateway judge key. Route lookup
completes before the agent and judge reads overlap. A failed read
leaves the cost unset on first ingest and keeps the stored value on re-ingest.
Ingest proceeds in both cases. A re-ingest that reads less also keeps the stored value,
as `cost_usd` does. A matching
receipt's replay keeps the agent's costs but still takes a larger judge reading
(`_receipt_replay_outcome`). If a failed or cancelled job has no Harbor result,
terminalization commits each available metered cost before later bookkeeping.
When result collection or ingest fails and terminalization retries, it also saves
available costs before cleanup. Rewrites keep the higher value for each key and
label agent costs taken from the meter as `model_gateway_snapshot`. The spend-only
row leaves result collection and recovery open. That stored source preserves the
metered amount across re-imports after recovery removes the spend-only marker.
The automatic retry's spend
ceiling counts it only for a judge the platform pays for. While the judge has this key, a
job with an agent `cost_usd` counts at least the judge share the launch budgeted
(`job_submissions.judge_estimated_usd`, `run-submission.md`). A retry with no agent
`cost_usd` counts its estimate, which holds that share, plus any judge reading past the
share, and one whose `cost_usd` is marked partial counts at least that. A launch job
with no agent `cost_usd` stays out of both the retained sum and the launch baseline. A judge on the agent's
key is in that key's metered spend, and floors at the share when the harness reported the job's cost (`jobs.cost_measurement_source`). Release revokes the agent's key first, then the
judge key, and tries each even when the other fails, so a judge cleanup that keeps failing
never leaves the agent's key live; the route stays unreleased for the cleanup pass until both
succeed. A pause hand-back drops both tokens. No key this code mints lists a second
model. STA-143 removed the two paths that served routes from before STA-101: an agent key
listing the judge through `extra_models`, and a verifier left on an agent key an older
worker had minted. It did so after a production count on 2026-12-04 found no unfinished
route needing either. A shared key an older worker had already minted would not be
re-minted. A finished route's spend still reads as above.

Before minting, `prepare` deletes any key under the alias `ge-job-<job id>`. Such a key exists
only when a worker minted it and died before saving its token. `revoke_virtual_key_alias` first
calls `GET /key/list?key_alias=<alias>&return_full_object=true&substring_matching=false`, which
LiteLLM 1.100.4 matches exactly, and reads pages of 100 until one holds a key whose `key_alias`
equals the alias. A key under a longer alias that a loose match returned causes no delete. A page
with no key list, a `total_pages` that is not a non-negative integer (a boolean counts as
not), or a row with no `key_alias` fails the revoke. When it finds a key it sends
`/key/delete {"key_aliases": [<alias>]}`, so LiteLLM picks the keys when the delete
runs and a key minted since the lookup goes too. A fresh job sends no delete. Until 2026-11-14 it
sent that delete with no lookup. LiteLLM logs each delete that finds no key as two ERROR
tracebacks, and on `ge-litellm-poc` that was 378 failed deletes a day, about 85% of the gateway's
errors. A release with no saved token and `revoke_se_key` go through the same call. A key minted
after an empty lookup outlives the revoke, as one minted after the old lone delete did, so its
caller must ask again; `stop_se_key` does.

On 2026-12-12, local LiteLLM 1.109.0 checked the name after resolving the alias.
Listing only the canonical name returned 403 for the selected model. Listing only
the login entry let that request reach its upstream and denied another model.

In the local 1.97.0 check on 2026-10-05, the old canonical-name grant reached only its
own login's entry. A request by entry alias got 403. A refused login key or a missing
entry ended in an error. An owner entry with the same name served only owner runs. The
deleted-entry result differs on 1.100.4 for names an operator route matches (below).
Letting logins share one `model_name` was measured too and rejected: a key granted the
bare name is spread across every login's entry.

Terminal release revokes the key and deletes its stored copy, then asks for a gateway cleanup
pass (`request_gateway_cleanup`), which deletes the entries the released keys held that their
login no longer needs. An entry waits for the last run on its gateway that names it to
release, whether its login was revoked or its key replaced; until 2026-11-19 a revoked login's
entry went at the first release that touched it, so a run still using it fell through to the
operator's key (below). The pass leaves a running run its key at its login's revoke, since an
entry deleted under a live key falls through; the run's own release asks for the pass, which
then deletes the entry. Each refused key version keeps its own retry deadline. A route
counts only on the entry's own gateway: the alias omits the gateway, and
until 2026-11-19 an unreleased route on a retired gateway held a replaced key's current entry.
The revoke asks each job whose agent route, or live judge or [seat](#hosted-team-seat-keys) route, spends the login to cancel, and
launch takes the credential's shared admission lock before any credential row lock (`claim_and_launch`)
and locks the job row before the secret registry in
`_capture_log_redaction_context`, so a concurrent revoke's snapshot waits for a judge route to
commit without deadlocking; until 2026-11-19 only the agent route counted, so a job whose grader
alone used the login was never asked and its judge key lived to the job's end. The cancel-to-release time is not measured. Two releases that commit together no longer hold each other's entry: the pass runs
after both commits.

What a run gets on an entry deleted under it was measured on LiteLLM 1.100.4 on 2026-11-18 (one
proxy process, the production config's catch-all routes, a local upstream). A canonical name no
operator route matches gets an error: HTTP 400, no healthy deployment, nothing sent upstream. A
name an operator route matches, such as `openrouter/<vendor>/<model>` under the static
`openrouter/anthropic/*` and `openrouter/*` wildcards, gets HTTP 200 on the operator's key: four
calls over 15 s all did, and the login's key answered again once its entry was written back.
Neither a gateway with several pods nor the real OpenRouter was measured.

`sweep_stale_login_models` runs in the gateway cleanup pass, after the keys are released, and
deletes the same two kinds of entry once no unreleased run on its gateway still names it,
marking each row removed: those of revoked logins, and those whose key was replaced in Stored
Credentials. An unreleased job route holds the entry with no time bound, a plugin run's only
while its key could still live (`VIRTUAL_KEY_DAYS`). A refused delete keeps a retry deadline
for that gateway and registration. An ask can clean other eligible work during the wait
(`okf/architectures/temporal-orchestration.md`, Gateway cleanup). The login's next run on that
model writes the entry with the new
key and price, and any of its runs still in flight then finish on them: the entry is one
per login and model, not per run. The sweep covers the current gateway only; before a
gateway is retired, its `ge-own-*` entries are deleted by hand. Terminal ingest and worker previews exact-scrub both
provider and all role virtual keys (`JobGatewayRoute` columns in `_SECRET_REFERENCE_COLUMNS` and all
`PluginRunGatewayRoute` rows for `job_id` via `gateway_redaction_materials`) before releasing routes
and deleting those vault secrets; post-release reads no longer find the deleted secret blob (the virtual
token itself is already revoked on LiteLLM, and token shapes still match).

A route admitted before 2026-10-05 names `ge-ci-<job id>` as both its model and its entry.
Such routes are not carried over: `GatewayRouteRequest` refuses an entry named like its
model, and the runner refuses the name. One existed, a throwaway, released before this change.
**460: the user-funded route belongs to a `LITELLM_BYOK` provider row, not to
CheaperInference.** `ModelProvider` (`model_providers.py`) carries `static_prices`
and reads `api_base`, `catalog_path` and `litellm_provider` from its provider's
`ProviderUpstream` row (`provider_upstreams.py`, 2026-10-22). DeepSeek is the second
such row: `https://api.deepseek.com`, `/models`, litellm's native `deepseek`
provider, and two models recorded live on 2026-09-22 (`deepseek-flash`,
`deepseek-v4-pro`) priced at DeepSeek's published peak rates, since its
`/models` lists no prices. Both rows were re-read on 2026-12-23 against DeepSeek's
pricing page: all six figures match, and `verified_on` is 2026-12-23.
Gradiated is the third (STA-1082, 2026-12-18): `https://api.gradiated.com/v1`,
`/models`, litellm's `openai` provider, so a saved key rides the existing
`ge-sk-openai` entry with no gateway config change. Its row carries no static
prices: `GradiatedModelsCatalog` joins the key's `/v1/models` ids to Gradiated's
public priced catalog (`https://api.gradiated.com/api/v1/models`, no key, followed
by `next_cursor`), whose `cost` is USD per billion tokens. It keeps entries whose
`type` is `chat`, whose `status` is `available` and whose `supported_uses` has `serving`, takes the context window
from `max_context_length` and efforts from `reasoning.supported_efforts`, and lists an
id only the key returns (a deployed fine-tune) unpriced. When the public catalog
cannot be read, every id the key returns is listed unpriced, so the key is never
refused for it. A `grad_` token of 16 or more characters is a masked key shape
(`sensitive-key-policy.json`) and is never admitted as a model id. Ids are author-namespaced
(`gradiated/Qwen/Qwen3.8-27B`); the own-key judge route keeps the second slash.
Gradiated refuses a `developer` message and any second system message (`instructions`
counts as one) with a bare 400, which failed Codex's first call (probe 2026-12-20). Its row
sets `one_system_message`, which `scripts/gateway_cache_rules.py` writes into
`ge_cache_rules.json` by `api_base`. The LiteLLM deployment hook (`one_system_message` in
`ge_callbacks.py`) then folds a call's leading system and developer messages and
`instructions` into one system message, and sends later ones as user turns. It does this
for Responses and chat calls alike, touches only message items (a Responses
`additional_tools` item keeps its developer role and place), and leaves a call with one plain
system message, or none, and no developer message as sent. Every other row's calls go as sent.
`OpenAICompatibleModelsCatalog`
(`provider_http_catalogs.py`) lists any such row: it reads each entry's `name`,
`effort.supported_levels`, context window and modalities, and prices a listed
model from the row. Each `ProviderPrice` carries `verified_on`, the day the
vendor's page was read: within `STATIC_PRICE_MAX_AGE` (30 days) of it the price is stamped
with the listing's time. Older prices keep their verification date and lapse. On a saved
key's route `own_key_priced` keeps using them (`ModelPrice.lapses`, 2026-12-24). Account
listings retain available models even when they carry no price.
`provider_sync.py` stamps each registration's `pricing_checked_at` and
`pricing_version` from the same day, and refuses an empty or wholly unpriced
listing before retiring anything, as the CheaperInference sync does.
`http_catalog_adapter` picks it for any `LITELLM_BYOK` row whose upstream names a
`catalog_path` and has no adapter of its own; a row without one gets no listing
adapter at all. A gateway-served API-key row (OpenRouter) lists a caller's
own account through `GatewayCatalogSource.list_account_models`: display reads
its stored `user_cli_models` key entry, and admission forces the caller's key
over the shared anonymous catalog. The `openrouter` row names API keys as its catalog
kind so `provider_for_credential` finds it (488). A row that names no catalog kind for a
credential answers `listing_unsupported`, not `provider_unavailable`, so the launcher can
tell "cannot list" from "provider down".

OpenRouter's live admission cache is keyed on its secret reference as well as its
id in `direct_openrouter_gateway.py`; `provider_http_catalogs.py` holds no
listing since 2026-11-21, so it lists on a replaced key at once. The
settings Edit replaces a key under the same credential id, so a replaced key
misses the old key's admission cache and any failure cached for it. The stored
display list remains until the replacement's listing result. A listing
already in flight when an edit lands is kept only if the key held still across
the fetch (`credential_models_catalog`, `single_provider_catalog`); otherwise it
lists again on the new key, up to three times. Because each edit
is a new key, the OpenRouter gateway drops lapsed 429 retry deadlines whenever
it sets one.
A user-funded route also records the key it was admitted on
(`job_gateway_routes.credential_secret_ref`, migration 466). The worker's
`resolve_gateway_api_key` refuses to launch once an edit has replaced that key.
Only a held campaign pledge whose own-key quote was fresh at submission and
expired by `fired_at` can be repriced; the route must still be unminted and
unreleased. New jobs store `ge_own_key_budget` in the existing
`harbor_job_config`, with the base estimate, total token allowance,
additional estimate and trial count. A campaign join replay returns its existing
group, including a legacy pledge without that field. The worker closes its read transaction
before fetching a fresh quote from the original account. The reprice reads
the fresh catalog's request fee and that stored trial count, the token bound
plus one request fee per trial, through the same attempt helper as admission.
Model calls inside a trial sit outside that bound. It writes the fresh fee
onto `job_gateway_routes.request_cost` with the other refreshed prices. When that account lists an eligible model
without a fresh price, admission can borrow its matching public OpenRouter rate.
The worker applies a refreshed quote only to the same credential version, route
and budget. When prices are missing or expired the admitted route remains usable.
Replaced or revoked credentials still fail the job's authorization check.


The public OpenRouter list is one stored row, not a list each API process holds.
`platform_catalogs` keeps one row per `catalog_public` provider (`endpoint`,
`models` JSONB, `observed_at`; migration `20261119_platform_catalogs`) and, since
2026-11-21, one per direct provider the operator gave a platform key (`openai`,
`anthropic`, `google`; `stored_provider_ids`), which the same two writers fill and
which that provider's page reads take (a gateway provider's `platform-gateway` row
is its own). A display
read (`DISPLAY_ALLOW_STALE`) of that provider takes the row through
`StoredPlatformCatalog` and serves it as fresh at any age, stamped with the row's
`observed_at`; before the first write it answers `provider_unavailable`. In the API the
row is read on the connection the request already holds: the `ModelCatalogs` dependency
binds the app's catalog service to the request's session (`catalogs_on_session`), and the
two places that open a session of their own, the start-up capability report and a Slack
answer that launches, bind it to that one. Reads started side by side on one session, a
saved key's list among them, take turns on that session's lock (`session_turn`). A request
that holds no connection when it asks, because it committed or closed first, reads the row
on a short session and gives that connection back before any provider call. So reading a
list never holds one pooled connection while it waits for another (STA-1547). A read that
fails in the database fails its request's transaction with it, and no other request: lists
read side by side have all ended before the first failure is raised (`gather_to_end`), so
none runs on once the session is closed, and the failed answer comes after the slowest of
them. A cancelled request cancels its reads and waits for them the same way. The worker's
service and the cost estimate's price lookup keep a short session per read. A launch
reads a `catalog_public` provider's row only while it is less than `PRICE_MAX_AGE`
(24 hours) old (`admission_snapshot`), and checks a direct provider live, as before,
whatever its row holds (`_public_stored_ids` in `jobs.py`). The native-key model check
(`validate_models_for_selected_credential`), the gateway route's launch-option check
(`gateway_option_models`), its effort-tier check and its frozen reasoning default all
take the row through the request's `ModelAdmission`, so a run group of any size reads
it once. The jobs, run-group, comparison, campaign start and join, and rerun routes
read it before the request's first write (`ModelAdmission.prime`), and so does
an agent retry (`POST /jobs/{job_id}/retry-agent`), whose native-key check reads it; a
retry of a priced own-key route (`model_route`) checks its key's own list through
`prepare_run`, as before, and a retry whose replacement already exists returns it
with neither check. Jobs, groups, comparisons, campaign joins and reruns pass a
read-only eligibility check to the primer. It runs before the first cold public
refresh or own-key account lookup and uses the same result for both. A refusal
or an existing launch key can skip those lookups. A stored own-key rerun replay
can still refresh a cold public row without looking up account prices.
A row that is missing, empty, a day old or more, or no longer validates is logged
as an error, with its age when it is too old. An eligible request then fetches
the list live once with no transaction open on its session and stores it
(`refresh_stored_catalog`). If that fetch fails, the row stands and, as before,
the native-key check refuses (`openrouter catalog <reason>`) and the launch-option check
refuses (`Gateway capabilities are unavailable`), while the effort-tier check and the
reasoning default refuse nothing. A missing public quote leaves the model unpriced.
The frozen reasoning default still
reads the row at any age when that fetch fails or lists no models, as before. The
public row check applies even when the launch uses a different provider. Concurrent
eligible requests that miss each fetch and store, and the advisory lock below keeps
the newest list. Plugin runs and Harbor checks
read the row when first needed and, on a miss, fetch live without storing,
once per check, so a plugin run fetches once per role. They are not primed, because
their transaction is already open before the check (a Harbor check has locked its task
or draft). A prime would have to run before that in both
Harbor check routes and all three plugin-run callers (analysis, refinement and event
launches). On a miss their fetch holds the transaction their earlier reads
opened, as it did before ticket 37. The own-key route price frozen for a plugin run's
agent and judge (`freeze_gateway_route`, `freeze_judge_route`) and for a Task QA chat
session (`task_qa.create_session`, after it flushes the session row) never reads the
row: `admit_own_key_price` gets no snapshot reader there, so a model only OpenRouter
prices borrows that price from a live admission fetch inside the open transaction,
and a prime would not change it. Own-key task and run-group
pricing borrows from the same stored snapshot when the credential's listing has no
current price for the exact model. A price keeps its own observation time.
Its age does not affect admission. A job checks its task
or draft and a group or comparison checks its runnable selection before admission
asks the credential's provider. Admission closes its read transaction before
each distinct account lookup, regardless of the public row's age or presence.
Children share the listing for the same credential within that request. Each
child still checks the credential's health and secret reference before enqueue.
An existing group launch key goes to the locked idempotency checks without an
account lookup. A standalone task or draft with a matching fresh retained quote
skips account preparation and goes to the existing intent checks. On a fresh
public row with a missing price, admission refreshes the list once before
writing any job, group or campaign if the credential needs to borrow that price.
If the public fetch fails, admission keeps the stored row and proceeds without
a new quote. A new pledge that can wait in a
filling campaign uses that same lookup even with a valid stored price, so its
borrowed quote starts at pledge time. An immediate campaign launch can borrow
the stored price. A fresh public membership lookup
uses its original snapshot for that request. A model OpenRouter retires
stays admissible until the row is replaced or turns a day old. A stored model
that no longer validates makes both `StoredPlatformCatalog` and `stored_gateway_models`
return no list and log an error. A credential's own list still fetches live, and the gateway holds nothing
for a keyless list. The worker's start pass and
the admin refresh (`POST /settings/credentials/catalogs/refresh`) fetch live and store
through `refresh_platform_catalogs`; no schedule row does (Code rule 10), so a display
read serves a list as old as the last of those two writes. `store_platform_catalog`
holds a per-provider advisory lock from its read to the commit and leaves a row whose
`observed_at` is newer than
the snapshot, so two writers cannot both report a change and a slow fetch cannot
replace a newer list; `refresh_stored_catalog`, which the sync and a launch's miss
share, stamps each catalog with the
database's `clock_timestamp()` read just before it asks, not the fetching process's
clock and not when the reply lands, so a fetch sent first never outranks one sent after
it, from whichever process. The
`platform_models` event goes out when the row is first written or its endpoint or
models differ, and a failed fetch leaves the row (the admin route answers 502
with the provider's reason). The start pass asks again after a failure-only backoff
(`_backoff_delay`, 5 to 30 seconds) until each list it could not read is stored, and asks
only for those (`PlatformCatalogUnavailable.failed` less its `empty`), so a rate limit at
deploy leaves a picker without OpenRouter for seconds, not until the next restart, and
the lists already stored are not fetched again. Two fetchers stay: the manual Cloud
Run `openrouter_sync.py` writes gateway rows, the worker writes the app row. A
credential's own cached list stays in the gateway until ticket 38. The CLI's one-shot
`build_model_catalog_service` sites in `cli.py` pass no stored reader and fetch live.

The gateway's own model listing (LiteLLM `/model/info`) is stored separately: one
`gateway_platform_catalogs` row per management URL and `PLATFORM_GATEWAY_PROVIDERS`
entry (`cheaperinference`, `deepseek`), written by the same `refresh_platform_catalogs`
pass from the worker's start pass and the admin refresh, which accepts
a gateway provider id; on an isolated stack `scripts/dev_db.py` first stores a placeholder
list for a provider with none, which a sync replaces once the gateway lists models for it;
each read is stamped by the same database clock, read just
before it is sent. The URL is the existing route lifecycle's `gateway_id`, so two
processes configured with the same URL share its row; unattributable legacy gateway
rows remain in `platform_catalogs` but are not read as gateway lists. Until the new
start pass or an admin refresh fills the scoped row, its picker is unavailable.
The separate table leaves the old provider-only writer working during migration.
`GET /agents` and `GET /judges/models` read the configured gateway's row through
`stored_gateway_models` and never call the gateway (`GET /agents` loads them only for a
caller who may spend owner keys and not on a `plugin_picks` read); `LiteLlmProxyClient`
holds no listing and sends no event. A gateway catalog's insert, delete or change
to its address, provider or models marks judge sources at commit when the old or
new key matches the deployment's watched gateway and provider. An unknown watch
during rollout marks every viewer. The selected address is part of the deployment
fingerprint, so a gateway switch marks the viewers at control-worker startup.
A price keeps the time the sync priced it (stored in the row only
when it differs from the row's `observed_at`). The sync marks a price older than 24 hours
`cache_expired` as it fetches, and a read marks nothing again, so a model priced fresh at
the sync stays in `GET /agents` and the CheaperInference and DeepSeek judge pickers after
its price passes 24 hours, until the next worker start or admin refresh. A BYOK run
can proceed with an expired model price. A provider with no row yet is skipped by the
roster and answers `provider_unavailable` in the judge picker. A list that comes back
empty, the public one or a gateway's, fails the pass and keeps its row, because a
provider that answers with no models has failed rather than listed none, and Refresh
answers 502 with it. The start pass logs the provider and its reason and does not ask for
that list again (STA-1469: a key the gateway did not hold was asked for without end).
Once the gateway lists models, a Refresh or the next worker start stores them; no event
does. Refresh of a gateway provider named on a server with no
LiteLLM gateway answers 502 too (`no LiteLLM gateway is configured`), while the pass
over every provider skips the gateway providers there. A failed `/model/info` read leaves
that gateway's provider row, names it in `PlatformCatalogUnavailable`, and does not
stop the other providers' rows from storing. A different gateway's fetch cannot replace
the row, whether its list is empty or non-empty.

A duplicate submission after the edit re-admits the new key and refuses a job
whose route has not activated as `gateway_key`-incompatible, rather than returning
a run that cannot launch; an activated route runs on the key it registered. Routes from before the column carry None and are not checked.

Every site that named CheaperInference now reads the credential's row:
registration probes the row's live catalog; `env_for` refuses the raw key for
every provider whose keyed rows are all `LITELLM_BYOK`
(`gateway_only_credential_providers`); admission (`_litellm_byok_intent` in
`jobs.py`) takes the row's harbor prefix and catalog and freezes the listed
model's price; the worker registers the login's entry at the upstream row's
`api_base` with upstream `<litellm_provider>/<model>`. The job names
`<harbor prefix>/<model>` from submit, so ingest has no alias to map back. The funding-route CHECK on
`job_gateway_routes` names every own-key provider (`own_key_gateway_providers`); its
text renders from the provider table (`db/gateway_routes_sql.py`). Migration
`460a1b2c3d4e` pasted it with `deepseek` added to `credential_provider`, migration
`f3b8d61c0a47` widens it to the five upstream providers, and `1082a1b2c3d4` adds
`gradiated` to both; each downgrade refuses while a
route names a provider the older CHECK lacks. The
`GE_CHEAPERINFERENCE_BYOK_ENABLED` switch gates every such row. The credential
preflight (`live_probe.py`) derives one bearer probe per `LITELLM_BYOK` row from
its upstream's `api_base` and `catalog_path`, so a key the vendor revoked is
refused before a VM is spent, for DeepSeek exactly as for CheaperInference. An
explicit `LIVE_PROBES` entry replaces the derived one: an Anthropic API key is probed
with `x-api-key` (`probe_anthropic_api_key`), not a bearer token.
`OpenAICompatibleModelsCatalog` refuses a listing that reflects the request
secret (`contains_secret`, shared with the CheaperInference normalizer), and
`provider_sync.py` stamps `pricing_checked_at` with the same bounded
observation the catalog uses (`static_price_observed_at`), since the proxy
loader applies the 24-hour rule to that stamp.
OpenRouter lists DeepSeek under the same `deepseek/` namespace and launch
targets are bare ids, so the gateway row is marked `shared_with_openrouter`:
`normalize_platform_gateway_model` keeps a bare `deepseek/<model>` on the
platform route as OpenRouter's (its pre-460 meaning), while a DeepSeek key
routes the same id through the native row. A platform-funded DeepSeek
registration is therefore not selectable by bare id; none is wired. A DeepSeek key
judges like every other own-key provider (Own-key judges, below).
`provider_sync.py` registers platform-funded rows the same way, skipping a model
the row does not price.

Locally invalid short keys are rejected by the scrubber shape rule before any
provider request. A direct provider's failed listing is held nowhere since 2026-11-21, so
the next read asks again; the 15-second failure cache and the single flight went
with the list cache. The OpenRouter gateway's own cache is unchanged.
Registration checks an existing credential fingerprint before provider I/O,
coalesces repeated validation per tenant and key for 15 seconds, permits only one
validation at a time per tenant, and caps process-wide provider validation at four
concurrent requests.
Credential revocation refreshes the locked row before its idempotency check so a
concurrent completed revoke never repeats secret deletion.

The login's gateway entry carries every available cache-read and
cache-creation token rate. Admission budgets each trial with the direct
OpenRouter attempt helper: the token allowance at the highest of the normal,
cache-read and cache-write input rates, plus the output rate, plus one request
fee per trial. Model calls inside a trial sit outside that bound. Cache prices
remain optional because not every provider model publishes
them. The fee is `job_gateway_routes.request_cost`: zero means a fee-free quote,
and NULL on a pre-deploy job means the fee is unknown. An unknown fee does not prevent activation. A matching standalone replay
can save a freshly checked price before minting; an already-minted route keeps
its stored quote. They share the login entry with
jobs on that model, so a later route with a different fee can still change the
entry under an active key; fee isolation is a follow-up. An admitted zero is sent
explicitly to clear a previous fee. The login entry sends that fee as LiteLLM's
`input_cost_per_request` and stores it on `gateway_login_models.request_cost`,
so a changed fee rewrites the entry. A platform row's `input_cost_per_request`
is read back into `ModelPrice.request_usd`. CheaperInference's catalog pricing
object publishes no per-request rate, so its parser leaves `request_usd` unset. A held pledge stores its trial count on
`ge_own_key_budget` inside `harbor_job_config`, because the stored agent list is
the unique harnesses and cannot recover a gateway order's target count.
A live account listing remains usable regardless of its price date.
Provider price timestamps without an explicit timezone are rejected rather than
reinterpreted as UTC. Submission and revocation share a credential-scoped
transaction lock: submission revalidates health while holding it, and revocation
cannot snapshot active routes until a concurrent route insert is committed.
Every worker launch rechecks the routing switch. A stale quote alone cannot stop a queued run.

Platform and BYOK rows are separate funding choices even when their canonical
model matches. Every runnable CheaperInference credential produces its own labeled
route and credential-scoped catalog so the user can select any stored key, not only
a designated default. If more than one key can fund a model and the platform route
is absent, the launch UI clears any prior route and requires an explicit matching
credential instead of silently falling back. A user-funded route is offered only to harnesses with retained
LiteLLM delivery proof. Since 2026-12-19 a retry of a user-funded route (an agent retry,
an operator run-group retry or an automatic one) keeps the source's key, model, alias and
protocol and takes its quote from `own_key_retry_prices` (`jobs.py`). It keeps the
source's quote while that quote is under `PRICE_MAX_AGE` and the key secret is unchanged.
Otherwise it prices the model from the key's list with `admit_own_key_price`, sharing one
`ModelAdmission` per retry batch, which also remembers a failed listing so later slots
skip it. When that list cannot be read (`OwnKeyCatalogUnreadable`, retryable or not), or
lists the model with no token rates while the source had them, the retry keeps the
source's quote with the key's current secret, since the key's owner knows its price. A key that is no longer runnable or that its provider rejects
(`CREDENTIAL_UNUSABLE`, a `ModelListUnread` but no `OwnKeyCatalogUnreadable`), or a model its list no
longer offers, is refused. Before this every such retry was refused with "BYOK retries
require a fresh model admission". A run-group retry of one is refused unless the requester
submitted the run (automatic retries act as the submitter), so the owner's group-retry
right never spends another user's own-key route. Directly bound credentials are
unchanged: an owner's group retry still re-resolves them for the submitter. Regrades of a user-funded route still refuse, and so
does the automatic retry of one that failed while grading (a grader regrade): a regrade
runs only the judge, and the user's key funds the agent.

An identical active-job submission is not a replacement retry. It rehydrates
the retained gateway alias, upstream model, credential UUID, prices, and catalog
provenance before contacting the provider, then runs the ordinary full intent
comparison. A temporary catalog outage therefore cannot hide the already-active
job, while any changed request is still refused as incompatible. The active row
is looked up again under the submission lock; if it changed while admission was
running, the gateway intent is rehydrated from that locked result or receives a
new job-scoped alias. Missing or expired BYOK quotes leave the rate unknown.
Before dropping a gateway entry to clear an omitted rate or setting, the worker
marks the alias removed in an independent transaction. If re-registration fails,
the next activation writes the alias again, including when the old price returns.

The worker rechecks durable cancellation immediately after the prepared route and
log-redaction context are committed and before `runner.submit`. A request that
lands in that window releases the virtual key and terminalizes
the never-launched job instead of spending through the prepared runtime.

`GE_CHEAPERINFERENCE_BYOK_ENABLED` is the shared API/worker containment switch
and defaults off. Disabled means no credential option, new credential custody,
BYOK roster route, admission, or new worker activation; cleanup of existing
routes remains available. The repeated per-harness BYOK route carries compact
canonical choice IDs while the full credential-scoped price catalog stays on the
server for admission.

A digest-pinned `catalogsync` image runs the same operation as a Cloud Run Job
every six hours. Its execution identity reads only the LiteLLM master key and
CheaperInference key; a separate Scheduler identity has only `run.invoker` on
that job. The interval provides four normal attempts before the API's 24-hour
freshness boundary. The task retries once; Scheduler retries only a failed Jobs
API invocation, while an accepted execution that later fails waits for the next
scheduled run or operator intervention.

Catalog prices are discovery and budget estimates. CheaperInference's settled
`billed_cost_usd` is authoritative because market routing can settle below the
catalog ceiling. The model registration's
`ge_cost_reconciliation=cheaperinference_usage_api` tag records the required
future reconciliation source; automated provider-usage ingestion is not yet
implemented, so trial spend remains LiteLLM's estimate today.

A self-hosted model's cost is the gateway's number, never the harness's. A harness
prices a model name it does not know at its own rates (Claude Code charged a local run
$1.69 at $5 and $25 per million tokens, 2026-10-06), and ingest used to keep any non-zero
harness cost. The entry is registered at price zero, so `_gateway_metered_cost` in
`results.py` stores the key's metered spend with source `model_gateway_snapshot`: for a
one-trial job, or for every trial of a job whose key spent nothing. Any other
self-hosted trial has no cost. Trials ingested before the change keep what they stored.

Terraform root: `infra/litellm/gcp` (Terraform core is pinned at exactly 1.16.4 (`required_version`), installed from `mise.lock`; `make` and `mise run` use that binary, never PATH's), state prefix `litellm` in the shared
`<project>-tfstate` bucket. The service account can read exactly the eight
secrets and connect to the one instance. Ingress accepts all traffic, but the
management service requires `roles/run.invoker`: the runtime facade, catalog-sync and
control-plane accounts and `management_invoker_members` hold it, and `allUsers` only
while `legacy_public_management_enabled` is true (default false). LiteLLM's key check
is the second layer. Sizing facts from the first apply: the container needs more
than 1 GiB at startup (Prisma client generation), the Cloud SQL API defaults to
the Enterprise Plus edition which rejects `db-f1-micro`, and Cloud Run resolves
image digests against Artifact Registry, not the digest Docker reports locally
after a cross-registry push.

`versions.tf` pins `google` 7.33.0 and `random` 3.7.2, and the committed
`.terraform.lock.hcl` carries `h1` hashes for the four platforms required by the
Terraform contract ([pre-push reviews](../runbooks/pre-push-reviews.md)), so
`init -lockfile=readonly` and `terraform test` leave the tree clean on both macOS
and Linux.

## Catalog search and single-provider reads (ticket 169)

`ge_core.adapters.model_catalogs` carries the retained-snapshot search that
backs the bounded OpenRouter roster: `rank_and_filter_models` filters a
pre-sorted `CatalogModel` sequence by an optional free-only flag and query,
then ranks matches 0 exact, 1 prefix, 2 substring over both the provider
model id and the display name, breaking ties by id. It never calls a
provider; it operates on whatever snapshot the caller already fetched, so
paging through search results costs no extra upstream I/O.

`single_provider_catalog` (`services/api/src/ge_api/services/model_catalogs.py`)
is `surface_catalogs`'s single-provider sibling: it binds one caller's
runnable credential for one provider, fetches that provider's catalog alone,
and re-checks credential health after the fetch the same way `surface_catalogs`
does, so a credential revoked mid-fetch still comes back `CREDENTIAL_UNUSABLE`
rather than serving models against a dead key. It exists because the roster
route now serves a searchable, paged OpenRouter catalog on demand instead of
embedding the full snapshot in the roster response.

## Evidence status — 2026-09-10

Cloud Run revision `ge-litellm-poc-00002-wkd` served 100% of traffic after the
CheaperInference secret binding was added. Readiness reported a connected
database, two live catalog syncs each found 60 models with no retirements, and
one paid `gpt-4.1-nano` proxy request returned the requested `OK`. Harness
eligibility still depends on the
[registry and retained proof](harbor-harness-matrix.md). Job/trial/phase usage
attribution limitations remain documented in [outcomes](run-outcome-classification.md)
and private Ticket 177.

The user-funded implementation is code- and migration-tested but is not production
acceptance evidence. Public enablement remains blocked on GW-05's LiteLLM database
recovery gate. Its backup/PITR and encryption-key restore rehearsal ran on 2026-12-03
([clone drill](../runbooks/cloud-sql-clone-drill.md)), but the rest of the
[recovery rehearsal requirements](../runbooks/platform-gateway-cloud-run.md#recovery-rehearsal-requirements)
are open. The existing operator-funded canary does not satisfy that user-key custody gate.

The first direct scheduled-job execution completed in 40.45 seconds. A second
execution triggered through Cloud Scheduler OAuth completed in 32.56 seconds,
upserted 60 models, and retired none; the schedule reported `ENABLED` with a
successful last-attempt timestamp.
Security-hardened digest `sha256:ffead06c…ff2fb` was then deployed and execution
`ge-litellm-poc-catalog-sync-dfwwb` completed with 60 upserts and no retirements.

## Per-task source builds (GE-265)

`PhaseManifest.source_build_protocol = 3` shipped in the runner images then; since
2026-09-23 the manifest code reaches the VM in the job's own ge-core wheel.
Task Dockerfiles build before agent/judge execution. Build subprocesses receive only
the frozen Docker client environment, not model or judge environment credentials.
Gateway routing and virtual-key allocation continue through the existing phase flow.

## Registry runtime follow-up boundary (232)

Managed-bridge validation does not alter gateway
host validation, frozen runtime origins, or virtual-key allocation and revocation.
Task-authored Compose network overrides now refuse before direct Harbor startup,
including for source-build tasks. This validates Compose configuration; it does
not establish BuildKit metadata isolation or a new gateway deployment.

## Immutable source dependencies (GE-265B)

Source protocol version 3 participates in the compatibility hash. Task-image
approvals are non-secret manifest data, validated before image staging; gateway
credentials remain outside dependency evidence.
See [source image approval](source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

Protocol 3 is the default for new phase manifests; readers also accept protocols 1 and 2 for shared-image jobs already in flight. This preserves the frozen protocol when workers attach agent output instead of breaking durable grader transitions.


## Isolated source-build networking (GE-265A)

Source-build protocol 3 adds mandatory build-network enforcement to the immutable dependency contract. The compatibility hash refuses older runners. Runtime gateway authorization remains separate: build permissions admit exact public HTTP/HTTPS destinations through the owned proxy, never model or judge credentials.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. Local authentication behavior remains unchanged.

## Owner-only platform spend (invite friends, 2026-09-25)

Only the owner (role `admin`) may launch or retry a run the platform gateway funds, except for local `dev_header` fixtures. Local OIDC logins require the owner. `services/owner_key_spend.py` holds the rule: `may_spend_owner_keys` requires `is_owner` or both `settings.is_local_environment` and the `dev_header` identity backend, and `spends_owner_keys` counts a route unless it is a caller's own key or every model on it is served by a self-hosted entry (the route's `entry_model` and its judge are both self-hosted aliases, whichever shape the route has). A route is a caller's own key exactly when it names a credential (`JobGatewayRoute.is_byok`); the `funding_route` column only restates that. `submit_task_job` and `retry_run_group_failures` refuse everyone else with `OWNER_KEYS_SPEND_REFUSAL`; the retry checks the acting principal because a clone keeps the original submitter. The agent roster omits the owner's-keys model route for a non-owner and says why, and the judge picker lists no judges billed to the owner's keys for them. Devs and contributors launch with their own provider credentials. The keys are the owner's own, so since 2026-11-14 (#1581) the refusal, the judge reason ("This judge is billed to the owner's own key."), the roster reason ("This harness runs only on the owner's own key.") and the route badge ("<Provider> · owner's key") all say that, on every lane. #1581 renamed the identifiers (`platform_spend.py`, `may_spend_platform`, `platform_funded`, `PLATFORM_SPEND_REFUSAL`) in code; the stored and wire values stay `platform` this release, and a later release drops `funding_route` and flips the names the API sends.

Agent retries and regrades take the same gate. `_retry_gateway_route` refuses a non-owner a cloned route on the owner's keys, and `_regrade_judge_route` refuses a switch to a judge billed to them, and `_regrade_source_judge_route` refuses a kept one (2026-10-10), so `POST /jobs/{id}/retry-agent` and `POST /trials/{id}/retry-grading` answer 409 `OWNER_KEYS_SPEND_REFUSAL`. A hosted team job has no shared agent route, so `team_submission.require_retry_seats` applies the rule to its gateway seats that name no key of their own (2026-12-22, STA-1076).

## Self-hosted deployment sampling (2026-10-04)

`ModelRegistration` carries a self-hosted model's sampling values and writes them
into the deployment's `litellm_params`. LiteLLM treats them as defaults: a value
is sent when the request carries none, and a value in the request wins. `top_k`
passes `drop_params` on the OpenAI route and is lost on the Anthropic route.
`/model/update` replaces `litellm_params`, so a removed value is cleared, except in a field
LiteLLM 1.109.0 declares, such as a token price, which keeps its stored value. The
measurements and the rules built on them are in
[Sampling per model](self-hosted-model-relay.md#sampling-per-model-2026-10-04).

Since 2026-10-06 the registration also carries the model's reasoning value and the
server's reasoning style. `gateway_defaults` writes it as
`extra_body.chat_template_kwargs.enable_thinking` for style `enable_thinking`, the
one entry default measured to switch thinking on both routes; `reasoning_effort` and
`thinking` set on the entry did not. The table is in
[Reasoning per model](self-hosted-model-relay.md#reasoning-per-model-2026-10-06).

## Management call failures (2026-10-05)

Since 2026-12-09 an upsert (`add_model`, `upsert_platform_model`) decides that a row is missing from
`GET /model/info`, never from the refusal's words: LiteLLM 1.109.0 answers an update of a missing id with
a bare `model not found`, which the old match on `Authentication Error, model not found` missed, so every
new saved key's first plugin run failed at route setup. A 400 or 404 refusal of an id the gateway still
lists, and every 5xx, raises as before. Only `/model/delete` still reads its refusal's words. When an
interrupted rotation's new row is gone, the upsert creates it before deleting the alias's other rows, so a
failed create leaves the old row serving.

A failed management call raises `LiteLlmProxyError` whose message names only the path and the
status (`LiteLLM /model/update returned HTTP 500`). The gateway's response body rides along as
`detail` for logs only, capped at 300 characters. `ge_cli_core.scrubber` first masks, by exact value,
the master key and every string the request sent under a credential-named key (a self-hosted
upstream key has no known shape), then masks credential shapes; when any sent value scrub could not mask (too short or
too uniform) still appears, no text is kept. One helper, `_gateway_text`, applies this to both the error detail and the
saved-but-not-live warning. The self-hosted refresh logs it per refused model.

For a self-hosted refresh registration (`ModelRegistration`), `add_model` accepts LiteLLM 1.97.0's reload-degraded 500 ("Model {update|create} was saved to the
database, but …", `raise_if_reload_degraded_serving`) as success: the DB write is durable and only the
handling pod's reload lagged, so the deployment is registered. The variant whose reload also dropped
other deployments ("Previously served model id(s) … are also no longer being served") is accepted
the same way and logged as a warning with the gateway's text under the same rule, so a degraded pod stays visible. A per-job BYOK route (`ByokModelRegistration`) stays strict: Harbor launches against it at once and
no earlier live copy exists, so its saved-not-live answer still raises.

## Skill2Env integration (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571), with its GCP conversion purpose and owner-selected native credential. It never allocated a gateway route or virtual key, so gateway admission, runtime origins and cleanup were unchanged by its removal. See [Skill2Env private task conversion](skill2env-authoring.md).


## OpenRouter launch effort (2026-10-12)

The catalog exposes each model's `reasoning.supported_efforts` only when
OpenRouter advertises `reasoning_effort`; an absent effort list offers no choices.
The launch form intersects that list with the harness's declared choices. The
pinned LiteLLM maps `max` to `xhigh`, so `max` is excluded until it can be transmitted
unchanged. Since 2026-11-09 a launch on a route that can pass a level must name one
(`_refuse_a_gateway_tier_without_effort`); a route that cannot keeps the harness default, except a direct OpenRouter target whose model lists a tier its CLI could take (`ModelRouteTarget.efforts`), which is refused with a pointer to the gateway. Since 2026-10-19 the
catalog also keeps OpenRouter's `reasoning.default_effort` (dropped when it is a tier
not offered, such as `max`), and a launch freezes it on the job's route, so a run
with no chosen effort reads `model default: <effort>`. Reselecting a model
after search keeps its refreshed catalog metadata and clears any effort it no
longer offers.

The OpenRouter wildcard deployment allows `reasoning_effort` through even for
models absent from LiteLLM's bundled catalog. Other unsupported parameters are
still dropped. This also forwards harness-supplied default effort on that route;
OpenRouter handles model support. The gateway config must deploy with the API
and web change. Terraform pins the config secret version in the service template,
so a config edit creates a revision that reloads LiteLLM. Job and run-group admission use the fresh full OpenRouter catalog;
self-hosted and other gateway providers retain their existing option restrictions.


## Retained run metadata (2026-10-12)

Completed run tables read recorded effort from retained agent metadata, including
multi-step Codex sessions. Explicit ATIF dollar totals can fill missing cost;
all step totals must be present before they form a trial total. A gateway usage
snapshot with tokens but zero spend does not establish the missing provider
charge. The table leaves that cost `Not recorded` unless another retained source
supplies it; current catalog prices are not substituted for historical charges.

## Own-key routes for every upstream (2026-10-22)

`PROVIDER_UPSTREAMS` (`ge_cli_core/models/provider_upstreams.py`) holds one row per vault
provider the gateway can call: LiteLLM provider, `api_base`, listing path, cache-marker
globs and OpenRouter author namespace. The platform table and the own-key rows both read it.
An own-key row is an API-key `ModelProvider` with no harness and an upstream row
(`litellm_byok_provider`); the `anthropic` row is new, listing through `AnthropicModelsCatalog`.
- **Gateway only.** An own-key route always goes through the gateway, for its virtual key and
  cache injection; `env_for` still refuses the raw key only for gateway-only providers
  (CheaperInference, DeepSeek), since Anthropic, OpenAI and OpenRouter keys also feed
  harnesses that take them natively.
- **Native path wins.** A harness that takes provider P's key itself (claude-code for
  Anthropic, codex and qwen-coder for OpenAI, the archipelago family for OpenRouter) gets no
  own-key gateway route for P: the roster skips it and launch (`_own_key_row_for`) keeps the
  native route. A direct port on that route still gets prompt-cache markers from the same
  rule, through `GE_PROMPT_CACHE_MODELS` (Prompt caching, below). Every other gateway-proven
  harness offers a route per saved upstream key; its choices are gateway selection ids, so an
  OpenRouter key's route offers bare ids. A launch may name one by its Harbor name instead
  (`openrouter/<id>`, as the launcher does with a live listing); `ModelTarget` keeps the bare id.
- **Listings.** An OpenRouter key's route lists that key's own account
  (`account_catalog`), since OpenRouter's public catalog ignores a key. The Anthropic,
  OpenAI, CheaperInference and OpenAI-compatible adapters take their endpoint from the
  upstream row (`_UpstreamListingCatalog`), which now names `/v1/models` and `/models` for
  Anthropic and OpenAI.
- **Prices.** The provider's own listing first, then the row's `static_prices`, then
  OpenRouter's catalog price for the same model (`ModelCatalogService.own_key_catalog`, which
  only the launch's own-key admission and the roster's own-key routes call; a native listing
  never fetches OpenRouter's catalog).
  Anthropic and OpenAI list no prices (probe `models-listing-fields.json`), so both take
  OpenRouter's. To borrow a rate for an eligible own-key route, listings and team
  previews use a fresh public OpenRouter snapshot. They keep the last priced row
  per public ID and match the registered namespace exactly. Within that namespace,
  names compare case-insensitively, treating dots and hyphens between digits alike
  and dropping a trailing `-YYYYMMDD`. A missing match or multiple distinct matching
  IDs leave the model without a borrowed rate.
  Direct team preview rates use the first available priced row for the exact
  provider and catalog model ID. OpenRouter uses its stored public snapshot while
  it is younger than `PRICE_MAX_AGE`. Other platform routes use the last catalog
  synced for that gateway and provider.
  A listed price 24 hours old or older counts as missing, so on an old list the row's price
  still comes before OpenRouter's (`own_key_priced`, which a team preview calls for a seat on a
  saved key other than an OpenRouter key; `run-submission.md`, "Team workflow preview").
  A static price past its 30-day window still prices a saved key's route, dated its
  `verified_on` day, so a model the row prices never takes OpenRouter's rate (2026-12-24).
  A listing that was stale only for expired prices reads fresh once every one has a current
  price.
- **Registration checks.** Only gateway-only keys list their catalog at save time; Anthropic
  and OpenAI keys keep the live probe they had.
- Google, xAI and Hugging Face get a row each once a live probe passes (principal, 2026-10-22).
- **Plugin runs (2026-11-07).** A plugin run on an API key takes the own-key route, and only that route: a key of any provider with an upstream row reaches any CLI whose row takes a key, the CLI speaking its own protocol (`gateway_channel`, from the row's `api_key_env`) and the key's provider being the upstream, as for a job. The settings page saves such a pick by the roster's gateway selection id (`openai/gpt-6-luna`, or OpenRouter's bare id), and `plugin_runs.picked_model` reads it as a job does (`own_key_model`): the route's model is `<prefix>/<id>`, the run and its key use `<id>`. A CLI row's `gateway_files` (path under HOME to text with `{base_url}`) are written beside its env; Codex's is a named-provider `.codex/config.toml`, since its built-in provider sends a compaction item gateways reject (Harbor `codex.py`, harbor-patches#38). A deployment with no gateway, or user-funded routing off, refuses the run (`gateway_required`); a sign-in is the only plugin credential that stays direct. `freeze_gateway_route` prices it with `admit_own_key_price` (the job admission's own check) into `plugin_run_gateway_routes`, and the plugin worker calls `ensure_login_model` and `prepare` at launch and `release` at finish. Its key's only model is the CLI's own id, aliased to the login's entry, and a CLI row's `gateway_env` pins the CLI's other model settings to it. The stale-entry sweep treats an unreleased plugin route as in use while its current key's 16-day lifetime lasts, aged from `minted_at`, which each activation sets, so a conversation's old row with a fresh key still holds its entry. A plugin that declares roles has one route per role, keyed (run, role): each route's `route_id` (`role_route_id`) is the run's own id for the `default` role and an id derived from the run and the role otherwise, and the gateway names the key alias (`ge-job-<route_id>`), the secret and the revoke backoff by it, so two roles never share a key. Task QA conversations take the same route, keyed on the session and minted per generation (`okf/architectures/task-qa.md`). Activation honours the user-funded routing switch as job activation does, and prices a route again with `admit_own_key_price` when its frozen price is past the freshness limit or the credential's key was replaced since, rather than refusing it. Finish marks the route `ended_at` before it revokes. The gateway cleanup pass (`_release_plugin_routes`, beside the job-route release) retries an ended route whose revoke failed; a live route keeps its key until it ends, even when its login was revoked. `PluginRunGatewayRoute` references are in the vault registry the orphan sweep and `migrate_secret_store` read; a route owns material only once `minted_at` is set (`_SECRET_OWNER_WRITTEN`), so an unminted route never blocks a migration. The pass revokes a page of routes concurrently and on any gateway the lifecycle reaches.
- **Refinement job roles (2026-12-22, STA-1435).** A role of a refinement job on an API key
  takes the same route: a `plugin_run_gateway_routes` row keyed `(job_id, "refinement/<role>")`,
  priced when the job is admitted (`refinement_roles.admit_roles`) and minted by the API itself
  when the job first asks (`refinement_access.role_access`), not by the plugin worker. A
  repeated ask gets the live key back. The key ends with the job's access, 16 days after
  admission (`GatewayRouteRequest.lifetime`), not 16 days after it was minted. Finishing the job or removing
  the credential marks the route `ended_at` (`gateway_cleanup.end_refinement_routes`), and the
  cleanup pass revokes it. The pass itself ends the routes of a job nobody finished once its
  access is over (`expired_refinement_route`) ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)).
- **Own-key judges (2026-11-09).** A judge on a saved API key goes through the gateway like
  every other own-key spend, and its provider key never reaches a grader. The selector is one
  namespace for every provider with an upstream row: `openai/byok/<harbor prefix>/<model>`
  (`OWN_KEY_JUDGE_ROUTE_PATTERN`, `own_key_judge_row`). RewardKit calls it through
  `OPENAI_BASE_URL`; `openai/` is the LiteLLM wrapper, so the gateway sees `byok/<prefix>/<model>`.
  The worker freezes the route at launch, priced by `admit_own_key_price`, as a
  `plugin_run_gateway_routes` row keyed `(job_id, "judge")`, then mints through
  `activate_gateway`. The grader gets its own virtual key (`JobSpec.judge_gateway_runtime`,
  `SecretPayload`, scrubbed like the agent's), whatever the agent runs on, so agent and judge
  spend stay apart. The launch does not resolve the JUDGE binding into the grader's environment.
  A task cannot name this deployment's gateway, so `local_runner` writes its host to Harbor's
  `verifier.extra_allowed_hosts` for every judge that calls the gateway; Harbor merges it into a
  verifier allowlist only, and public and offline verifiers keep their policy.
  When the job ends the worker marks the route ended, and the job's release step revokes this
  key with the job's own (`release_gateway`); the reconcile that revokes plugin keys still
  catches one the step did not. Because the launch does this, fresh runs, retries, regrades, rounds
  and added judges share one path. A new provider becomes a judge with no new selector, SQL
  shape or migration once it has two rows: a `PROVIDER_UPSTREAMS` entry, which gives it an
  own-key prefix, and a `MODEL_PROVIDERS` row that serves `ModelSurface.JUDGE` with a catalog
  the picker can list. `test_every_row_the_gateway_can_call_is_offered_as_a_judge` fails when
  a row gets the first without the second. Google has neither: it has no upstream entry, and
  its row is run-only. While own-key routing is on, a judge named on its provider's own route with a key
  (`openrouter/<vendor>/<model>`, `openai/cheaperinference/<model>`) is moved to that row's
  `own_key_judge_prefix`. This happens at submit, and on a regrade for the judge and key it
  inherits (`_judge_key_through_gateway`). Only an agent retry of a job stored with the old
  selector keeps its direct key. Submit refuses a saved-key judge with no key, with another
  provider's key, or when `GE_CHEAPERINFERENCE_BYOK_ENABLED` is off; a regrade refuses one
  when no gateway is configured. `/judges/models` disables the
  rows that have only this route while it is off, and a row lists only the kinds it takes.
  CheaperInference's platform-billed row opens to a non-owner who holds a key of their own only
  while own-key routing is on. With routing off, that key has no route to grade on, so the row
  keeps the owner-only reason.
  Every route that names a judge credential (submit, regrade, run groups and campaigns, the
  gate, Harbor checks) asks `assert_usable_for_run` in the judge role, which refuses a
  credential whose provider and kind no judge row takes (`serves_judge`). Cursor, Meta and
  xAI credentials run agents only, so each of those routes refuses them as a judge credential.
  A run-group retry of an agent attempt or of a grader-stage failure is the one exception: it
  replays the original job's credentials after the ownership and health check only
  (`reresolve_for_retry`), so a run-only judge binding saved before this refusal is replayed
  as it was. A run-group regrade of a retained trial calls `retry_grading_job` and is refused
  like any regrade. A Google
  API key is refused beside any `REWARDKIT_JUDGE` selector and accepted when the job names
  none at submit: the `google` row serves `ModelSurface.TASK_JUDGE`, the judge a task's own
  rubric names, but the launch no longer hands it to the verifier (next bullet). Cursor, Meta and xAI with no selector
  are unverified against LiteLLM (2026-11-21, issue 2493).
- **A task-default judge on a CLI proxy.** The same rubric inspection below drops
  an unused judge binding before the worker reads its secret. A single listed
  rubric model selects the matching native judge CLI, model and default effort.
  Incompatible or mixed rubrics need an explicit judge. No gateway route is created.
- **A task-default judge on a saved key (2026-11-21, #2527).** When the job names no
  `REWARDKIT_JUDGE` and binds a saved API key as judge, the worker reads every rubric TOML
  the task and its steps carry (`task_judge.RUBRIC_GLOBS`) and never gives the verifier the raw
  key. The logic is `ge_worker/judge_inspection.py`; the rubric and script scans run in a
  thread, not on the event loop, and a file's bytes are transferred once per digest. A grader
  script under `tests/` or a step's `tests/` (`task_judge.GRADER_GLOBS`) is read, on a launch
  naming no judge, whenever the saved API key lands under a variable, a judge routed or not, so a task naming no judge is refused
  up front too (a gateway-only key, DeepSeek's for one, lands under none); one that names a variable the saved key would have landed under
  (`OPENAI_API_KEY` for an OpenAI key)
  fails the launch first, since task code never gets a saved key on any route; a name built at
  run time is not seen and falls back to the grader's own error, and a `task.toml` that only
  declares the variable in `[verifier.env]` does not count. Only common script extensions
  are read (`py`, `sh`, `bash`, `js`, `ts`, `mjs`, `rb`, `r`); a task reference that is not a
  stored bundle, a file over the 2 MiB read cap, or a task's tests-folder TOML files (read
  as rubrics) and matched scripts together over the bundle's 64 MiB expanded-view budget (`MAX_EXPANDED_VIEW_BYTES`, one
  budget across both reads, checked from the manifest's sizes before the scripts are
  transferred), fails the launch the same way, since
  its graders cannot be checked; when no rubric names a judge the key is dropped, so a script
  over the 2 MiB cap is left out there (`skip_over_cap`) and does not count toward the view budget, the others are still scanned, a
  task over the view budget is not scanned and its launch goes ahead as it did before, and a
  rubric file that cannot be read still refuses.
  Every rubric naming one model on the key's own provider (`openai/gpt-5-mini` on an
  OpenAI key; `openai/cheaperinference/<model>` on a CheaperInference key, the row's own
  litellm wrapper `judge_route_prefix`) freezes that model as an own-key judge route and sends the verifier
  `REWARDKIT_JUDGE=openai/byok/<provider>/<model>` with a per-job gateway key, as a named
  selector does (the runner delivers the selector to a verifier that does not declare it,
  `test_task_env_fill.py`); a task naming no judge drops the key, which changes nothing since current Reward Kit
  refuses to guess one (`NoJudgeError`); a task vendoring Reward Kit 0.1.8, which defaulted to
  `anthropic/claude-sonnet-4-6`, loses that grading on an Anthropic key (at most 4 of the 962
  sampled tasks), since no rubric names a model to route. Any other rubric set (several models, a CLI judge, an
  env reference, another provider's model, a gateway reseller's key given a model not its own,
  or a Google key, which has
  no upstream row) fails the launch as `credential_unusable` with the reason in the run's
  error (the script refusal names the script and the variable and gives no judge to name),
  on the local and GCP Batch lanes and for every retry, regrade, run group and gate launch,
  since all of them launch through the worker. A sign-in credential is not read this way.
- **Fields a provider refuses (2026-11-09).** `ProviderUpstream.gateway_drop_params` names
  request fields the gateway removes from every call on that provider's entries, sent as the
  entry's `additional_drop_params` and recorded on `gateway_login_models.drop_params`, so an
  entry written earlier is rewritten at the login's next launch. DeepSeek drops
  `response_format`: both models answer 400 to any `json_schema` format on `/v1` and `/beta`
  (probes `2026-11-09-direct-key-judges/`), and a RewardKit prompt asks for JSON and its parser
  reads plain text.

## Prompt caching (2026-10-18)

`ProviderUpstream.cache_control_points` is the one marker rule. A model is marked when
its id matches `cache_marker_models`, or `marks_on_write_price` is set and the catalog
lists a cache-write price, or `vendor` matches `cache_marker_vendors` (case-insensitive).
`cache_marker_points` names per-family injection points as `(glob, points)` rows; the
first match wins, and every other marked model gets the system message and the last
message.

OpenRouter sets `marks_on_write_price` and keeps `cache_marker_models=("anthropic/*",)`,
the same pattern as the static `openrouter/anthropic/*` wildcard. Its only points
override is `google/*` on the system message. A marker on the last message doubles
Gemini's prompt tokens and cost (OpenRouter `google/gemini-3.7-flash`, measured
2026-11-07: about 11,860 tokens and $0.0050 against about 5,930 and $0.00050 with the
system marker alone, about 10x). Qwen, Claude and GPT keep both points. An unpriced
Google model is not marked. The same day, `qwen/qwen3.7-flash` and
`anthropic/claude-haiku-5.5` read the cache only when marked.

CheaperInference marks catalog vendor `Anthropic` in any case, and keeps `claude-*`
because own-key logins call the rule with no vendor. The catalog sync passes vendor,
so both paths mark the same Claude ids. It also marks the two Alibaba ids measured
that day, `qwen3.5-flash` and `qwen3.7-flash`, as exact `cache_marker_models` entries.
The other Alibaba models stay unmarked; those probes marked the system block only and
missed the Gemini last-message double-count.
CheaperInference's `cache_write_input_per_million` defaults to the input price, so
`marks_on_write_price` stays off. OpenAI and DeepSeek native upstreams list neither
field and are never marked.

The static wildcard, the CheaperInference sync, the static-priced provider sync,
own-key login entries and the OpenRouter catalog sync call this rule. The
CheaperInference sync passes the catalog `provider` as `vendor`
(`CatalogModel.vendor`); that catalog field used to be dropped, while
`CatalogModel.provider` stays the platform id. The provider sync passes nothing
new. An own-key login passes the write price stored on its route and still
passes no vendor, so a priced OpenRouter model is marked and a vendor-only id
is not. The login payload uses the rule's points, so a priced Google model
marks the system message only. The OpenRouter sync passes the catalog's
cache-write price and writes whatever points the rule returns, including the
system-only points for `google/*`. A model with no write price and no
`anthropic/*` match stays unmarked. `sync_openrouter_catalog` registers one
exact row per priced public-catalog model and retires only rows tagged
`openrouter` that left the catalog. A parse that drops a few rows still
upserts the priced ones and keeps those ids, so a variable-priced row such
as `typesafe/jev-router` is not retired and does not block the refresh. While
one of those rows names no model, nothing is retired. A bad body, a duplicate
id, or a drop past the existing floor still refuses the run before any write.
An update that still carries a cache rate the payload dropped is not applied,
so the row rotates. Every platform sync shares that check. The roster does not probe that provider, and
OpenRouter is not a platform-billed judge, so those rows do not change the
agent or judge pickers. The OpenRouter Cloud Run job has no scheduler. The
only scheduled reconcile stays the CheaperInference job, because the pinned
image entrypoint ignores `GE_PROVIDER_SYNC_ID`. The OpenRouter task timeout
is one 1800-second pass; that bound is not a measured catalog time.

An SE key's call is the fifth caller (2026-11-11). It is served by a keyless
`ge-sk-<litellm provider>/*` catch-all, and one catch-all serves two upstreams
(`ge-sk-openai` is OpenAI and CheaperInference), so the entry cannot hold the points.
The hook (`ge_callbacks.py`) reads the rule from `ge_cache_rules.json` beside it into
`CACHE_RULES`, one row per provider API origin, and finds a call's row by the
`api_base` its saved key's credential holds. A row names the marker globs, the
per-family points, the default points and `price_rows`, the prefix of the gateway's
own rows when the upstream marks on a write price (`openrouter/`).
`cache_points` reads the row for the call's model, and the hook sets
`cache_control_injection_points` on the call unless the client named its own. It
takes a write price from `litellm.model_cost["<price_rows><model>"]`, where LiteLLM
registers each synced catalog row under its name. It passes no vendor, as an own-key
login passes none; on 2026-11-11 the live CheaperInference catalog (577 rows) had no
model marked only by its vendor. LiteLLM may also inherit a cache-write price from its
bundled map for a row the catalog priced without one, which the catalog sync does not
see.

The hook runs in LiteLLM's image, which has no ge-core, so the rules reach it as a
file. `scripts/gateway_cache_rules.py` writes `ge_cache_rules.json` from
`gateway_cache_rules()`, which is every `ProviderUpstream` row's `cache_marker_rule()`
by its `api_base`. Terraform mounts the file in `/callbacks` as a third version of the
`callbacks` secret. After a row's cache marker fields change, run the script;
`test_the_hooks_rules_file_is_generated_from_the_registry` fails until the file
matches, and `test_the_gateway_mounts_every_file_beside_the_hook` fails for a file in
`callbacks/` that Terraform does not mount. The hook's own matching is compared with
`cache_control_points` for every row, every glob the row names and both price states
(`test_the_hook_marks_every_upstream_as_the_one_cache_rule_does`). Nothing is stored
per key: every held key, old or new, gets the rule from the call after the hook is
deployed.

A wire check on 2026-11-11 ran LiteLLM 1.100.4 with this hook against a local
server that recorded each provider request, and counted the markers that arrived for
an unmarked call. Each provider origin's rule was also given a local stand-in address
for the check. Main's hook sent 0 in every row.

| Saved key's provider | Route | Model | Markers sent | Rule |
| --- | --- | --- | --- | --- |
| Anthropic | `/v1/messages` | `claude-haiku-5-5` | 2 | 2 |
| Anthropic | `/v1/chat/completions` | `claude-haiku-5-5` | 2 | 2 |
| OpenAI | `/v1/chat/completions`, `/v1/responses` | `gpt-6-luna` | 0 | none |
| DeepSeek | `/v1/chat/completions` | `deepseek-chat` | 0 | none |
| CheaperInference | `/v1/chat/completions` | `claude-haiku-5.5` | 2 | 2 |
| CheaperInference | `/v1/chat/completions` | `qwen3.7-flash` | 2 | 2 |
| CheaperInference | `/v1/chat/completions` | `qwen3.6-plus` | 0 | none |
| OpenRouter | `/v1/chat/completions` | `anthropic/claude-haiku-5.5` | 2 | 2 |
| OpenRouter | `/v1/chat/completions` | `google/gemini-3.7-flash`, write-priced | 1 | 1 |
| OpenRouter | `/v1/chat/completions` | `google/gemini-3.6-flash`, no write price | 0 | none |
| OpenRouter | `/v1/chat/completions` | `qwen/qwen3.7-flash`, write-priced | 0 | 2 |

A client that marked its own system block reached the provider with its 1 marker and
none added.

Real providers were probed the same day through a local LiteLLM with each hook, the
platform's OpenRouter and CheaperInference keys held as saved keys
(`.notes/plans/probes/2026-11-11-saved-key-cache/`). On OpenRouter
`anthropic/claude-haiku-5.5` the second unmarked call read 0 of 7,842 prompt tokens
from the cache with main's hook and 7,824 of 7,845 with this one. CheaperInference
`claude-haiku-5.5` read 7,825 of 7,846 unmarked with either hook: it caches Claude
without markers. Anthropic, OpenAI and DeepSeek were not probed with real keys,
because `.env` holds no platform key for them.

The hook sets the points only on chat, messages and responses calls
(`MARKED_CALL_TYPES`). On an embeddings call LiteLLM sent the field to the provider as
an unknown request field, so every other call type goes without it. On
`/v1/responses` LiteLLM marked only the Anthropic route (1 marker, the system block);
Claude through CheaperInference or OpenRouter arrived unmarked there. The platform's
own row `openrouter/anthropic/claude-haiku-5.5`, called with the master key, got 2
markers on chat and 0 on `/v1/responses`, so this is LiteLLM on every route kind. Text
completions are not marked.

The last row is LiteLLM, on every route: its OpenRouter request builder removes
`cache_control` unless the model id contains `claude`, `gemini`, `minimax`, `glm` or
`z-ai` (`CacheControlSupportedModels`, the same on LiteLLM's main branch that day).
The same check called the synced row `openrouter/qwen/qwen3.7-flash` as a platform job
does, with the points the catalog sync wrote, and 0 markers arrived there too. So a
write-priced OpenRouter model outside those five names is unmarked through the
gateway whatever the rule returns.

A direct-lane job never reaches that proxy route. `LocalHarborRunner._credential_channels`
asks `provider_upstream` for each admitted target's `cache_control_points`, passing that
target's `input_cache_write_usd_per_token`. When any target needs markers, the agent
channel alone gets `GE_PROMPT_CACHE_MODELS` (`PROMPT_CACHE_MODELS_ENV`): a JSON object of
harbor model name to that model's points. Google stays on the system message, because that
is what the rule returns. Nothing is written when no target needs markers or the provider
has no upstream row, so an unmarked run's environment is unchanged. `scoped_model_kwargs`
is the one reader: a model that is a key gets `cache_control_injection_points` on the SDK
call. An empty string is absent and leaves the call unmarked. Any other value that is not a JSON object fails that call and names `GE_PROMPT_CACHE_MODELS`.
Every direct port uses that function, including `archipelago_responses`. Atlas LHAW
still adds its own Claude breakpoints. LiteLLM 1.109.0 can add configured points to
partly marked direct SDK requests up to its provider breakpoint limit. The name is
not a user job-env selector.

On the gateway, `fill_end_marker` removes configured points for client-marked chat
and `/v1/messages` calls before LiteLLM 1.109.0 can apply them. A harness that marks
its own keeps its points, with an end marker added in the case below.
`gateway_login_models.cache_markers` records whether an entry holds markers, so an
entry written before this change is rewritten on its login's next run. When
a rewrite clears a price or marker, the service commits the invalidation
through the async engine before removing the old entry. This also applies to
sessions bound to an individual connection. After a merge,
the CheaperInference catalog sync puts the rule's markers on existing database rows.
The static OpenRouter wildcard is unchanged.

`fill_end_marker` (`ge_callbacks.py`, called at the end of
`async_pre_call_deployment_hook`) puts the end marker back on one kind of client-marked
call (2026-11-20). A client that marked only its system prompt got no end marker, so
every turn of its conversation was written to the cache in full. The fill acts when all
of these hold:

- The call type is `acompletion` or `anthropic_messages`.
- The call's points (the deployment's own, or the SE rewrite's from `cache_points`)
  include the last-message point.
- An assistant message comes before the last message.
- LiteLLM's own judgment, `targets_openai_prompt_cache_breakpoint` (given the model,
  `custom_llm_provider`, `api_base` and `prompt_cache_options`), says `cache_control`
  and not OpenAI's `prompt_cache_breakpoint`. It says the latter only for an OpenAI
  model that takes the breakpoint, on OpenAI's own API or with `prompt_cache_options`
  set; such a call goes as sent, and no production deployment carries the end point
  there.
- The client's markers number 1 to 3. `_markers_in` counts a `cache_control` or
  `prompt_cache_breakpoint` on a message, on a block of its content, on a system block,
  on a tool (or its `function`) and on a `tool_calls` entry's own
  `cache_control`, a marker nested in a block's own `content` included, because Anthropic
  counts those toward its limit of 4. LiteLLM counts a tool call's own `cache_control`
  (`anthropic_cache_control_hook.py`, `_tool_call_carries_cache_breakpoint`) and copies it
  onto the `tool_use` block (`prompt_templates/factory.py`, `convert_to_anthropic_tool_invoke`).
  The walk reads that one key and not the entry's `function`, which holds the tool's
  arguments. It reads no tool schema and no `tool_use`
  input, so a property called `cache_control` there is the client's data and counts
  for nothing.
- The last message holds no marker anywhere: on the message, on any of its blocks, or
  inside a block's own content. Such a marker is the client's end marker; it stays as
  sent, TTL included, and the fill adds no second one.

The fill sets `cache_control: {"type": "ephemeral"}` on the last block of that message
and turns a string `content` into one text part. It returns a new kwargs holding a new
message list and a new last message, because the call record logs the client's own body.
The hook removes the call's configured points from the same copy. LiteLLM's automatic
points stand down on the marked request, so the provider gets the client's markers
plus one, 4 at most. Request-level automatic caching uses one slot. The hook
uses LiteLLM's external count for that slot and the tool markers.
The trigger is the deployment's last-message point and no model list, so a `google/*`
route (system point only) and a model its rule leaves unmarked get no fill. A tool
message's string becomes one text part, which Anthropic's transform nests inside
`tool_result.content`. `test_a_call_marked_short_of_its_end_gets_the_end_marker` runs
LiteLLM's own pass and Anthropic's transform on the hook's output with no network.
`test_the_fill_puts_what_litellm_itself_puts_on_each_providers_wire` runs the Anthropic,
Vertex AI, Bedrock Converse and OpenRouter transforms on a filled call and on the same
conversation with no client marker, and both send the same markers. OpenRouter keeps
markers only for a model whose name holds `claude`, `gemini`, `minimax`, `glm` or
`z-ai`. The OpenAI rows `gpt-6.2-astra` and `gpt-6.2-sol` get an end point through a
cache write price in the pinned cost map, and OpenRouter drops both LiteLLM's marker and
the fill's, so the wire is the same (probe 2026-11-20, LiteLLM 1.100.4).
The fill has its own counter because LiteLLM's skips a marker nested in a tool result:
a `/v1/messages` call with 4 markers, one of them nested, came out with 5 (probe
2026-11-20). `test_a_marker_inside_a_tool_result_counts_toward_the_four` holds that call
to its client's body.

The fill leaves these calls as sent. A request with no assistant turn goes as sent,
because a conversation's first turn has no later request to read its end marker, and a
one-shot request (a RewardKit judge, a task verifier) gains from an end marker only when
it is resent unchanged. A request that already carries 4 markers, or marks its own end,
goes as sent. So does one whose last message is a blank string, such as a tool that
printed nothing: a text part must hold text, and LiteLLM's own end pass sends a tool
message's blank string as the tool result's content (probe 2026-11-20, LiteLLM
1.100.4). A blank user message goes as sent too, so it lacks the marker LiteLLM's own
pass would give it; Anthropic's reaction to a blank text part was not measured (no paid
request). `aresponses` goes as sent too, because LiteLLM does not stand its points
down at the Responses layer. A localhost stub provider (2026-11-20, LiteLLM 1.100.4, no
paid call) received 3 markers from a Responses call whose list `input` the client marked
on its first item only: the client's, the end and the system one. It received 1 from a
chat call that marked only its system prompt. A Responses call with a string `input`
arrived with the system marker only; a string cannot hold an assistant turn, so it falls
under the first case. The fill sets no `record_gateway_injection` stamp, so LiteLLM's
`litellm_gateway_injected_cache` spend field does not credit its marker; GE code reads
that field nowhere, and two spend-row test fixtures carry it as null.

A local LiteLLM 1.100.4 probe on 2026-10-18 sent the same prompt twice per route:
- OpenRouter and CheaperInference Claude read the cache only when marked. Unmarked
  CheaperInference Claude wrote it on every call.
- GPT and DeepSeek cached on both providers with no markers, as did Gemini on
  OpenRouter when the call was implicit. Gemini on CheaperInference cached in neither
  form.
- Markers on OpenRouter Gemini counted the prompt twice (both injection points). The
  2026-11-07 measurement above isolates that double count to a marker on the last
  message.

OpenRouter keeps a session on the provider holding its cache when the body carries
`session_id` or `prompt_cache_key`, which Harbor's client sends. With
`forward_client_headers_to_llm_api` LiteLLM forwards a client `x-session-id`
(probe 2026-11-07: a header-only session stays on one provider, and the client's
`x-api-key` is not forwarded upstream); when that header is absent the runtime
facade adds a stable per-job `x-session-id` hashed from the virtual key, and still
passes the body through unchanged. The same flag would also copy every other
`x-*` header that reaches LiteLLM, including the facade's
`x-serverless-authorization` hop token and `x-request-id`, neither of which was
a provider header before the flag. `strip_provider_headers` drops those two
before the provider call. The facade allowlist is what reaches LiteLLM, so a
Cloud Run job cannot add an arbitrary `x-*` header.

Writes are metered apart from reads:
- Harbor records each call's `cache_write_input_tokens` (harbor-patches PR 36), and the
  universal projector no longer counts a harness's write keys as reads.
- `retained_cache_writes` gives `finish_run` a trial's write total, or `None` unless
  every trajectory reports one. The direct OpenRouter route prices that total at the
  catalog's write rate.
- `cost_attribution.n_cache_write_tokens` keeps the count for the replay identity.
  Ingest, `sync_cost_attribution` and reconcile write it from `checked_cache_writes`;
  NULL means unknown, and `backfill-cache-write-tokens` fills only those null rows.

## Serving provider (2026-11-07)

OpenRouter names the provider that served a call in the response's top-level
`provider`. The OpenAI-shaped route returns it to the client. The Anthropic
route (`/v1/messages`) drops it before the client sees it, and a harness client
drops it too, so a client-side read cannot cover every gateway call. LiteLLM's
success callbacks still see `response_obj.provider` on both routes.

`ServingProviderStamp.async_logging_hook` (`infra/litellm/callbacks/ge_callbacks.py`,
loaded as `ge_callbacks.proxy_handler_instance`) runs before the spend row is
written. It sets `spend_logs_metadata.served_by` on both `metadata` and
`litellm_metadata`. The Anthropic route reads the second; stamping only the
first does not land. A provider that is not a string, or longer than 100
characters, is not stamped. The module is mounted at `/callbacks` and named on
`PYTHONPATH`, because Cloud Run cannot nest it under `/config`. The local
`mise run litellm` task puts `infra/litellm/callbacks` on `PYTHONPATH` for the
same reason: LiteLLM only loads a callback from beside the config file otherwise.

`LiteLlmProxyClient.key_usage` groups spend rows by model and serving provider
into `GatewayUsage.providers`. It reads the GE `served_by` stamp first, then
LiteLLM's `upstream_provider` from the spend row metadata. A row without either
still counts in the job totals. Each provider group records calls, prompt
tokens, cache-read tokens and cache-write tokens. A cache count is null unless every row in the
group reports it. `projection()` is unchanged, so the stamp is not copied into
trial payloads.

When a gateway job settles, the worker upserts one `job_serving_providers` row
per group, keyed by job, model and provider, in the same transaction as the
rest of the settle. A replay writes those totals again and does not add them.
Deleting the job deletes the rows. `cache_share_by_provider` reads the calls,
tokens and cache-read share. There is no UI, no backfill and no
`provider.order`.

Direct-lane ports (2026-11-14, #1610) call LiteLLM from the runner, so their
calls skip the gateway. Atlas, APEX-SWE, the Archipelago family, EnterpriseBench
and EnterpriseOps all share one tally, `Usage` in `benchmark_agents/model.py`.
It counts each reply's explicit `provider`, falling back to LiteLLM's
`upstream_provider` response metadata, and writes `{provider: calls}` into
`agent_result.metadata.served_by_calls`. Replies without a provider leave the
counts as they were. Archipelago Singleshot passes the assembled response's
provider metadata and original reported usage for completed and retained partial
streams. Singleshot also reads LiteLLM 1.109.0's stream provider when OpenRouter
names it only on a usage chunk that LiteLLM retains internally (#1894).
`test_litellm_openrouter_provider.py` exercises both reply formats against a local
OpenRouter-shaped server. Every ingest
(`ingest_job_result`, which the worker, corpus import and CLI import all call)
then runs `record_trial_serving_providers`. It sums the job's stored trials into
calls-only rows, which hold calls and no tokens, through the same upsert as the
gateway path. The model is the trial's `provider/name`, `calls` is set, and the
three token columns are null. Migration `5d2e8b7c1f43` made `prompt_tokens`
nullable for this. Harbor leaves a multi-step trial's top-level `agent_result`
null, so its counts come from the steps that ran an agent
(`step_results[i].agent_result`, picked by `STEPS_WITH_AGENT_JSONPATH`). Each
ingest deletes the job's calls-only rows and writes the sum over every stored
trial in the same transaction. A model and provider whose sum passes
`MAX_METRIC_COUNT` (2^63-1, the most the bigint `calls` column holds) get no
row, the same as a trial's bad count, and the job's other rows are still
written. Gateway rows count spend log entries, so this applies only to
calls-only rows. A replay writes the same totals, a trial that
lands later is added once, and a corpus re-import with no receipt, which
replaces a trial's payload, leaves only the new counts. A job with a
`job_gateway_routes` row is skipped, because the gateway log already counts its
calls under the gateway's model name.

On a conflict, a row with token counts wins. A calls-only row is inserted for a
new key and replaces another calls-only row. It never changes a row that has
token counts, so that row's calls and tokens still describe the same calls. A
gateway row replaces a calls-only row. `cache_share_by_provider` reports a
prompt-token total, like a cache count, only when every row in the group has
one. Harbor's own LiteLLM client (terminus-2, computer-1, dspy-rlm) is not a
bypass: the pinned provider table accepts only `openai` for them, through an explicit
endpoint that GE sets to its gateway, so the direct OpenRouter route cannot run them
(`harness_accepts_provider`, `direct_openrouter_gateway.py`) and the gateway's spend log
records their provider. The bypass is the direct OpenRouter route's nine CLI agents
(cline-cli, deerflow, goose, grok-build, hermes, junie, kimi-cli, openclaw, trae-agent;
`direct_route_records_no_provider`): each makes its own calls with the user's key and the
direct job has a `JobModelRoute` and no gateway route. Since #1610 an order of such CLIs on
the submitter's OpenRouter key that names no gateway takes the own-key gateway route anyway
(`_own_key_gateway_model` in `submit_task_job`), so its calls log a provider. A catalog
price with a per-request charge still takes that route: the quote adds the fee once
per trial and the route stores it as `request_cost`. It stays direct,
as before and with no new refusal, when own-key routing is off, the order names several
models or the CLIs' registry plans differ, no smoke-proven registry plan fits, a named
launch option is not carried by every CLI of the order or not listed for the model in the
gateway catalog, the key is not the submitter's OpenRouter key, the launch names no
`credential_id`, a cloud lane (gcpbatch or GKE) cannot dial the gateway (`gateway_when_reachable`
mirrors the worker's launch check, so local Docker is never held back), the own-key budget
(`_launch_estimate_usd`, whose blended floor can exceed the direct quote) fails the spend
ceiling (an active gateway job of the same order skips that check: the order is answered
with that running job, which starts no new spend), an active direct job of the same order
is still running (it is replayed as it started, never refused as a changed gateway intent;
if that job ends before the submission lock the order runs direct as before, and a gateway
job another request started in that window makes a retriable 409), the order names a judge
the gateway serves (self-hosted or CheaperInference, which the direct route refuses; before
STA-101 the redirect would also have put that judge's alias on the agent's key, TM-26),
or `_litellm_byok_intent` refuses it (a platform-billed judge, an unrunnable
key): `submit_task_job` then drops the redirect and runs the order direct, so the direct
route's refusal text stands. A run
group's aggregate ceiling check still sums each job's stored estimate, so several redirected
jobs can pass one by one and fail together where direct jobs would pass; that case is left
open.
junie has no base-URL seam, so it has no plan and stays direct; the `ge-ingest` job-submit
command has no gateway lifecycle and stays direct. A multi-model web order is one job, so it
stays direct too.

Whether a model caches, and whether marking helps, is measured with the
[prompt-cache probe](../runbooks/prompt-cache-probe.md). It is one manual command
(no schedule). It prints rows in the shape of this table, each with `evidence` and
`probed_on`, and it does not edit the table.

## Named credential guard (2026-11-08)

`ServingProviderStamp.async_pre_call_deployment_hook` (`infra/litellm/callbacks/ge_callbacks.py`)
refuses any call naming a credential that holds no key, because LiteLLM falls back to the
gateway's own provider key when a named credential is missing. A call it lets through goes
on to `fill_end_marker` (Prompt caching).

## One SE key reaches every saved API key (2026-11-10)

An SE key (Settings > API keys, `ge-sk-<prefix>.<secret>`) calls models on every API key its owner
saved, from any machine. The URL picks the saved key by name, and may also name the model and the
reasoning level, `/k/<name>[/<model>][/<level>]/<route>`:

```
export ANTHROPIC_BASE_URL=https://gateway.standardenvs.com/k/anthro_4_2
export ANTHROPIC_AUTH_TOKEN=<SE key>
```

Anthropic-style lines use `ANTHROPIC_AUTH_TOKEN`, not `ANTHROPIC_API_KEY`: a signed-in Claude Code sent
only its own sign-in token with the latter and the SE key with the former (live check 2026-11-10).
The one row is `saved_key_routes.PERSONAL_KEY_ENV`; a job's runtime env keeps `ANTHROPIC_API_KEY`.

This replaced #1650's one key per saved key. Sign-ins can't be used this way.
`GE_METER__LITELLM_PUBLIC_BASE_URL` is the address Settings shows; unset, it shows the runtime address.

**Front door** (`services/gateway-runtime`). A path `/k/...` needs a key starting `ge-sk-`, or it
answers 401. It strips the known route suffix (`/v1/messages`, `/v1/chat/completions`,
`/v1/responses`, ...), reads the name, a trailing level from `URL_REASONING_LEVELS`, and the model in
between (it may hold slashes), and sends them as `x-ge-saved-key`, `x-ge-model` and `x-ge-reasoning`
with the internal LiteLLM key `sk-ge-se-<hash>` derived from the SE key. The body and the response
pass unchanged. A named address serves every route a job key has and one more, `POST /v1/systemone`
(`_NAMED_ONLY_EXACT`, 2026-12-22, [ADR-0087](../adrs/adr-0087-classification-through-the-gateway.md)):
LiteLLM's route for decisions models such as OpenRouter's Jev, which OpenRouter refuses on chat. Without
`/k/<name>` it is 404, so a job's key gains nothing. The dataset worker classifies through it when its
two gateway settings are set. The front door holds no database and no secrets. It runs the image pinned in
`infra/litellm/gcp/variables.tf`, and `test_gateway_runtime_pin` fails when the facade's source differs
from what that image was built from. #1677 and #1724 changed the facade without a new image, and
after #1724's release on 2026-11-10 production answered every `/k/` path 404.

**LiteLLM.** An SE key's LiteLLM key is minted when the SE key is made (`mint_se_key`), allowed every
model, alias `ge-se-<prefix>`, metadata `{ge_user_id, ge_se_key}`. Its `se_key_access` row commits
before the mint with `minted_at` NULL, and a stop revokes by that alias (`revoke_se_key`), so a key LiteLLM made but never
answered for is still revoked with the SE key; `grant_se_key` stamps `minted_at` only once `mint_se_key` succeeds and the key and owner still work (`_still_works`).
The row commits unreleased, so a `released_at` the grant finds set means a stop ran during the mint (an owner deactivated and reactivated mid-mint, say).
That stop may have revoked before LiteLLM held the key, so the grant leaves `minted_at` NULL and writes an `se_key` ask, whose stop revokes the alias (`test_an_owner_reactivated_during_the_mint_gets_no_live_key`, deleted in STA-107).
The key stays unconfirmed and its owner issues another one, since minting it again would undo that stop.
Every stop-ask trigger skips a released row, so this ask is that key's only revoke: a failed one is logged and the ask kept for the next pass (`test_a_failed_revoke_after_a_stop_during_the_mint_is_logged_and_retried`, deleted in STA-107).
Migration `4b7d2e8f1c3a` backfills `minted_at` solely from `gateway_call_records` rows matching `(user_id, se_key_prefix)` with `key_kind = 'se'`; because pre-PR-#2396 call records carry no `se_key_prefix`, existing SE keys stay `minted_at` NULL and read `ApiKeyRead.reaches_models = false` on `GET /settings/api-keys` until their next recorded SE call through the gateway confirms them in one `minted_at IS NULL`-guarded batch `UPDATE` inside `store_call_records` (or until a new key is granted). `ApiKeyRead.reaches_models`
on `GET` and `POST /settings/api-keys` shares one SQL predicate (`se_key_reaches_models_expr`): true only while `minted_at` is set, `released_at` is NULL, the key is unrevoked and unexpired, and its owner can still sign in (`can_sign_in`). For a call on such a key,
`ServingProviderStamp.async_pre_call_hook` names the credential `ge-sk-cred-<sha256(user/name)[:32]>`
and reads that one row from LiteLLM's own database on every call, so an edit or revoke counts on the
next call on every instance (p50 1.01 ms on local Postgres, 2026-11-10). It sets the call's
`api_key`, `api_base` and model `ge-sk-<litellm provider>/<model>`, served by a keyless catch-all in
`infra/litellm/config.yaml` that drops what the provider's row refuses (a test pins each one to its
row). It also sets the cache markers that the hook's `CACHE_RULES` row for the credential's `api_base`
gives that model (Prompt caching, above). A level from the URL is sent as one `reasoning_effort`, which LiteLLM's model map turns into each
provider's own field, after the body's own thinking and effort fields are cleared; a model missing from
LiteLLM's map loses the level (`drop_params`), and so does every `/v1/systemone` call (local check
2026-12-22). A call that names no saved key, or one its owner does not
have, is 403; a call naming no model is 400. A retired credential is blanked to `ge-revoked` and never
deleted, since a missing one makes LiteLLM fall back to the gateway's own provider key.

**First use** (`hold_on_first_use`). When the row is missing or blank, the hook asks the API once,
`POST {GE_GATEWAY_API_URL}/internal/gateway/saved-keys` with `x-ge-gateway-token`, through the web
relay `/api/internal/gateway/saved-keys` (the API listens only on the VM). The API checks the token
(`GE_METER__GATEWAY_HOOK_TOKEN`; unset or wrong is 401), refuses while own-key routing is off (503),
answers 404 unless the owner can sign in and has a saved API key by that name that a run could use
(`credential_health` in `RUNNABLE_HEALTH`, so a revoked or expired key is refused, and Settings shows
it no gateway lines), and otherwise
records the key in `gateway_key_credentials` and sets its tracked name only if it is NULL. It writes
the current name on the live gateway only when that name matches the tracked name; a pending rename
therefore queues another worker ask and returns 503 so the caller can retry; the new name resolves
after the worker processes it. The callback carries no gateway identity, so this path still
cannot repair first use on a retained gateway.

After fetching the secret, the API commits a `saved_key_write` ask before each first-use hold.
It records the credential ID, live gateway, name and a deadline on the database clock.
With an identity provider, the hold gets six client timeouts. Each PATCH, POST and fallback
PATCH can spend one on identity and one on HTTP. Other gateways keep four client timeouts.
The API reads the remaining time after commit and counts the read against it.
A missing ask or spent deadline skips the hold and returns 503.

The API marks the write settled when the hold returns or raises an error. After success it
rereads the key, cleans up a rename or revoke, and deletes that write's ask. On failure the
same commit that marks settlement adds a `saved_key` ask for the credential. A lost reply
can hide an overwrite of a newer value under the same name, so the worker must sync the
current value even if the name is still live. The API also attempts cleanup. Without a
registered replacement, it leaves the failed hold's named ask for the worker. If cleanup
fails, the API returns 503 and keeps the named ask, restoring it if the worker removed it.

The API blanks the name during cleanup even if a different live key has registered that
name on the same gateway and remains unretired. The first use may just have overwritten
the replacement. In that case, after the blank succeeds the API commits a replacement sync
with removal of the named ask and returns 503 so the caller can retry.
If the blank fails, the API commits the replacement sync and keeps the named ask.

The worker processes each write separately. It leaves a live name alone. For a stale
name it blanks the recorded gateway unless a replacement meets the same conditions.
It spares that replacement and queues a sync once the write settles or expires.
The worker removes an orphan ask. For an existing credential it deletes the ask once the
write settles or expires and any required cleanup succeeds. A hold that LiteLLM applies
late, after a timeout, is the pre-existing unordered case.
A key never called never leaves the vault.

**Edits and stops** (`services/api/src/ge_api/services/se_key_access.py`). Triggers append a
`gateway_sync_asks` row in the writing commit: a saved API key's secret, fingerprint, name or revoke
(`saved_key`); an SE key's revoke, its owner's deactivation or identity deletion, or its
`se_key_access` row being deleted (`se_key`, carrying the prefix and gateway so a cascade can still stop it). The
worker's `run_gateway_sync` wakes on `queue:gateway-sync`, settles each subject once and deletes the
asks it read; a failure keeps them and backs off from 1 s, doubling with no ceiling. A new ask
does not cut that wait short; `remote-lane-reconcile`'s `wake_gateway_sync_asks` step (every 5 minutes
at default reconcile cadence, while an ask waits) ends it. A saved key with no
`gateway_key_credentials` row needs nothing. Otherwise the worker writes its current state to the live
gateway and each configured retained gateway, attempting every target and keeping the ask on a failure.
A rename blanks the old name everywhere before recording the new one and writing its value, so a
rename that fails halfway is finished by the next, and a settle overtaken by another blanks the name
it wrote; a revoke blanks it. The worker reads it again and writes again while it moved, up to three
times, with no lock: a later edit has its own ask. A write that fails, and the last write of a settle
that ran out of rounds, is left blank, since either may land after a newer settle that nothing
repeats; the next call then asks the API again. A lock was tried and dropped, as its waiters held
pool connections the holder needed.
With own-key routing off only revokes reach the gateway. An SE key is revoked on LiteLLM only once
the key no longer works; a revoke that lands while the key is being made may be settled before the
key exists, so the grant's own re-check writes the ask and leaves a released row released; a key
deleted meanwhile took its row with it, so the re-check writes the ask alone. Until 2026-11-21 the
re-check reopened a released row, so after a reactivation that landed after its failed works check
the ask's stop found an unreleased key that worked and kept the key a lost mint made
(`test_a_reactivation_after_the_grants_failed_check_keeps_the_release`, deleted in STA-107). `stop_se_key` revokes on every ask
whose key no longer works, even when `released_at` is already set, and on every ask for a released
row even while its key works, since nothing mints a released key again. It commits `released_at`
before the alias lookup, so a grant whose re-check runs after that commit finds the row released
and writes the ask, and one whose re-check ran first had already minted a key that lookup finds
(`test_an_owner_reactivated_while_a_stop_looks_the_key_up_gets_no_live_key`, deleted in STA-107). A mint whose answer
was lost may make its key after that lookup, and the re-check cannot see a release still
committing, so the grant writes the ask whenever the mint did not answer
(`test_a_lost_mint_asks_a_stop_while_a_release_is_still_committing`, deleted in STA-107); with no stop, that ask's
stop finds the key unreleased and working and leaves it in LiteLLM, still blocked
(`test_a_lost_mint_with_no_stop_keeps_its_key_blocked`, deleted in STA-107). Until 2026-11-21 a lost mint whose
re-check found the key working and unreleased wrote no ask, so a stop still committing then left
the late key live. Since 2026-11-21 `mint_se_key` sends `blocked: true`, so LiteLLM 1.100.4
answers every call the key makes with 401 until the grant posts `/key/unblock` with the bearer
(probe 2026-11-21). The grant posts it only once its re-check confirms the key, just before it
stamps `minted_at`, and a failed unblock (404 for a missing key) takes the grant's fail-closed
revoke (`test_a_failed_unblock_revokes_the_blocked_key`, deleted in STA-107). It commits the re-check's read first, so
the call holds no pooled connection (`test_the_unblock_holds_no_database_transaction`, deleted in STA-107); a stop
that deletes the key before the unblock, or a key deleted during it, leaves no live key
(`test_a_stop_landing_before_the_unblock_leaves_no_live_key` (deleted in STA-107),
`test_a_key_deleted_during_the_unblock_is_revoked`, deleted in STA-107). A key LiteLLM makes after its answer was
lost therefore serves no call, so no recorded call confirms it through `store_call_records` as
one did before; its owner, told the key reaches no models, issues another. A call on it gets
LiteLLM's 401 `Key is blocked`, which the API keys guide's refusal table lists with the step to
revoke it and create a new key (`test_the_guide_lists_each_refusal_the_gateway_gives`). If the
grant's revoke fails after an unblock LiteLLM applied but never answered, the row stays
unreleased, so revoking the SE key still deletes the key
(`test_an_unblock_whose_answer_was_lost_is_revoked` (deleted in STA-107),
`test_a_lost_unblock_whose_revoke_failed_is_stopped_with_its_se_key`, deleted in STA-107). `/key/list` still returns
a blocked key, so a later stop finds and
deletes it. Before 2026-11-21 such a key was minted unblocked and served its owner's calls. Job
route and judge-certification keys are not minted blocked: LiteLLM picks their text and returns
it only in its answer, so a key made after a lost answer is held by no one. A failed revoke
leaves the row released and its ask kept. The re-check reads the row after its works check, so a
stop that commits while that check runs is seen as a release, and the key a lost mint made after
that stop's empty lookup is revoked by the ask
(`test_a_stop_landing_during_the_grants_recheck_is_still_seen`, deleted in STA-107); before 2026-11-21 it read the row
first, and a stop that landed during the check left that key live.
Until 2026-11-21 the stop committed `released_at` after
the revoke, so an empty lookup answered after the owner was reactivated and the mint confirmed left
that key live with nothing to revoke it. Until 2026-11-15 a stop that looked the alias up before
the mint and released the row after the grant's re-check wrote its ask left the key live too, as
that ask found the row released and did nothing
(`test_a_mint_landing_inside_a_stops_revoke_is_still_revoked`, deleted in STA-107). A repeated revoke costs one
`/key/list` call and logs no error.

**Rules this sets for users.** A saved key's name is lowercase letters, digits and underscores, unique
among one person's live rows; two people can use the same name, and a revoked key's name can be used
again. Existing names were renamed once by `20261109_one_se_key.py`. A blank name takes the provider's,
numbered when taken. A call through an SE key must name one of its owner's saved keys (403 otherwise).
A model or level named in the URL replaces the one in the body. Editing or revoking a saved key, or
revoking an SE key, takes effect on the next call once the worker has settled it. An SE key made before
this shipped must be made again to reach models. An SE key has no scope limits, so it acts as its owner
across the API.

## Call records (2026-11-10)

Each gateway call a person owns is kept as one gzipped JSON object in the private bucket
`<project>-gateway-calls`, unless they turned recording off. A call is owned when its LiteLLM key's
metadata names a person: an SE key's `{ge_user_id, ge_se_key}`, or a job key's
`{user_id, job_id[, trial_id]}` from `mint_virtual_key`, which plugin and task QA routes also use. A
call on any other key is not recorded. A call made with a sign-in goes to its provider directly, so it has
no record, though a judge in that run on a saved API key has its own gateway key
(`judge_gateway_runtime`) and is recorded.

**Callback** (`infra/litellm/callbacks/ge_call_records.py`, `ge_call_records.proxy_handler_instance` in
`config.yaml`). It is a second version of the `callbacks` secret, mounted beside `ge_callbacks.py`.
`async_log_success_event` runs after LiteLLM has answered, at the end of a stream for a stream.
`async_log_failure_event` runs before the error reaches the client, so it builds the record at once and
writes it from a background task. The record (`ge.gateway_call.v1`) holds the call id, session, Claude
Code agent and parent agent, Codex thread, trace ids, owner and saved-key name, route, the model as the
client named it, provider, stream flag, status and error, start, first token, end, usage, cost, the
client headers in `KEPT_HEADERS`, the client's body and the response. Start is
`proxy_server_request.arrival_time`, because LiteLLM's own start on an Anthropic stream is the first
upstream byte. The body is the one the client sent, so a client's system prompt and tools are in it.
LiteLLM logs the body as the pre-call hooks leave it, so before the saved-key hook rewrites the
model and reasoning fields it keeps the client's own values on `proxy_server_request`
(`CLIENT_FIELDS`), which no provider is sent; the record puts them back and keeps the address's
`x-ge-model` and `x-ge-reasoning` as headers. Cache marker points the hook added are dropped the
same way; points the client named itself stay.
The body drops the fields LiteLLM or the hook added (`api_key`, `api_base`, `litellm_credential_name`,
LiteLLM's own `metadata` with the request headers, and the `stream_options` LiteLLM injects), and the
provider key's value is cut from the whole record before it is written.

The session is the first of `x-claude-code-session-id`, `session-id` and `thread-id`. The object is
`users/<user>/sessions/<group>/<start>-<call id>.json.gz`, where the group is the session, else
`trial-<id>`, else `job-<id>`, else `none/<date>`. Each call has its own object, written with
`if_generation_match=0`, so two instances never write one name. The indexed fields are set as object
metadata (`object_metadata`). A failed write logs the call id and the error class and never fails the
call. GCS allows 8 KiB of custom metadata. The record feeds the transcript row and the fallback
`minted_at` stamp. The 2026-11-24 production log search found no upload rejections over two weeks.
`global_disable_no_log_param: true` makes LiteLLM ignore a body's `no-log`, which otherwise skips
every callback (probe 2026-11-10). LiteLLM logs a stream the client stopped reading as a success with
error code 499, and the record calls it `client_disconnected`. The gateway's Cloud Run service gets CPU only
while a request runs, so a write still running after the response is throttled; only an instance stopped within about 10 s of
its last call can lose one (throwaway `cpu_idle` service, 2026-11-10). The checked-in configuration
sets `cpu_idle = false` (instance-based billing), which takes effect when Deploy's `gateway` job next
applies the service; from then such a write is not throttled, and only an instance shut down before
the write ends can lose it.

<!-- Review finding declined (PR 3039 r4): dated notes are this bundle's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->
**How a callback change reaches the gateway.** Each callback file is a version of a Secret Manager
secret that the service mounts at `/callbacks`, and the service template names each version, so only a
Terraform apply of `infra/litellm/gcp` moves the gateway to a newer file. Until 2026-11-30 no workflow
applied that root. The callbacks secret kept its 2026-11-11 versions while #2396 added the SE-key,
trace, timing, cache and error-code metadata, so 22,115 rows (2026-11-11 to 2026-11-28) were indexed
with those columns empty. Deploy's `gateway` job now plans the gateway, the runtime facade
(`runtime_proxy`, since 2026-12-01) and the two catalog sync jobs (since STA-1500) with the versions they mount whenever a merge changes
`infra/litellm/`, and applies the plan only when `scripts/terraform_roots.py check-plan` finds no
secret version it destroys or leaves on a policy other than `ABANDON`, and `scripts/gateway_plan_guard.py` finds nothing
else in it ([the gateway runbook](../runbooks/platform-gateway-cloud-run.md) section 1). A fresh plan of
the whole root after the apply that still shows any change turns the job red as `Terraform drift`.

**Backfill.** `uv run python -m ge_worker.call_record_backfill --bucket <project>-gateway-calls`
reads each row the old callback wrote (`ended_at` and `trace_id` both NULL; every record since
#2396 carries `trace_id`, and `ended_at` whenever LiteLLM gives a numeric end time),
downloads its object, builds the row with the callback's own `object_metadata` and the worker's
`_call_record_row`, and sets only columns that are NULL. It also confirms unminted SE keys as
`store_call_records` does, from rows that carry a start only: the backfill's run time is not
a call's time, so an undated row confirms no key. It is a dry run that rolls back unless given `--apply`, commits one
batch at a time, and a second run reads only rows whose object was missing, unreadable, or
held neither field. Each batch links trials in the session that filled it, so a dry run's
count matches what `--apply` links. A filled row is not scanned again, so run `--apply` once
the jobs in flight when the new callback rolled out have finished: a call whose trial lands
later stays unlinked.

**SE-key run summaries (STA-509, storage, [ADR-0051](../adrs/adr-0051-gateway-key-run-summaries.md)).**
The gateway's stored session identifies a run within the indexed call's owner and SE key prefix.
A call with no session is a run of its own. W3C trace IDs and time gaps do not decide membership.
The run id is a SHA-256 of the owner, key prefix and session (or the call's object name), so the
summary copies neither the session header nor the object name.
The worker and the [workflow run API](trace-data.md) use the same `gateway_run_id`
function. The API returns the cost to the workflow owner while the summary remains,
including after key revocation. Settings still requires the key to be unrevoked.

The call record's nullable `run_summary_id` names the run that has counted the call. Only the
rows the index insert's `ON CONFLICT DO NOTHING` returns add to `gateway_key_runs`, so a
redelivered notice adds nothing. The same transaction updates the call count, the token and cost
sums, a known count beside each, and the earliest start and latest end. An unknown value does not
count as zero usage. Each delete (owner deletion, expiry, the creation-time backfill) subtracts
only the counted rows its `RETURNING` names. The legacy metadata fill locks the source row, then
subtracts its old contribution and adds the new one. Each summary upsert locks its runs in key
order. After a removal, one `UPDATE` recomputes start and end from the run's remaining calls, and
a run with no calls left is deleted. Zero publishes only the named summary columns (never the call
index or its object locators); the Settings > API keys Runs panel subscribes to the expanded active
key. The query anchors the related summaries on the verified account's matching unrevoked key row;
a missing key is not an empty run list. Without a live replica the panel is unavailable, and
pending or refused reads show no cached rows. Known usage and cost counts distinguish unknown,
partial and zero values.

Once the new worker has replaced the old one and the jobs in flight at the callback rollout have
finished, as above, run the existing `call_record_backfill --apply`.
It also counts each unmarked SE row that names an owner and key prefix into its run, in keyset
batches, without downloading objects, and leaves every other SE row uncounted. An old-callback
row (above) with no prefix whose object is missing or unreadable is read again by each later run
and counted once its object supplies a prefix. Once the fill has set a row's `ended_at` or
`trace_id`, no later run reads it again. Separately, the worker's `backfill_creation_times`
deletes an index row whose object is missing and whose `object_created_at` is NULL.
Each batch locks its source rows and writes their markers and summaries in one transaction. A
rerun does not count marked rows again, and a dry run commits nothing. The migration changes no
rows, and no timer rebuilds the summaries.

No object names a trial: job keys are minted per job (`litellm_route_lifecycle.py`, with no
trial id), and a 2026-11-30 sample of 360 objects found no `owner.trial_id` and no
`ids.parent_agent`. The backfill gives each job call it scanned with no `trial_id` the one trial of its
job with an agent window (`started_at` to `finished_at`) that holds the call's `started_at`. A
trial's windows are its own `harbor_payload.agent_execution` and each `step_results[*].agent_execution`
(a multi-step trial leaves its own NULL). A call in no trial's window, or in two trials', keeps
`trial_id` NULL. New calls are not linked this way, and `parent_agent` stays empty.

**Switch.** Settings > API keys shows "Keep a record of my gateway calls" (`users.record_gateway_calls`,
default on; `GET` and `PUT /settings/gateway-calls`). A change writes a `record_switch` ask on
`gateway_sync_asks` (trigger `gateway_sync_record_switch`, which fires only when the value changes),
and the worker's `settle_record_switch` writes the LiteLLM credential `ge-rec-<sha256(user)[:32]>`
with the one value `{ge_record_calls: on|off}`, because LiteLLM refuses a credential with no values.
Like `settle_saved_key`, it re-reads the row after each write, so when two workers on one database
drain the same ask, an older value landing last is written over; a switch still changing after
`SETTLE_ROUNDS` fails the drain, so its asks stay for the retry.
The callback reads that credential with `read_saved_key` on every call, as the hook reads saved keys,
so a change counts from the first call after the worker writes it. A gateway database with no credential
for the person, such as a new one after a gateway move, makes the callback ask the API once,
`POST /internal/gateway/record-switch` with the same token and web relay as First use. The API answers 503
with no gateway configured; otherwise it runs `settle_record_switch` from the row, and the callback reads the
credential again. Until that write lands, or when the API answers anything but 204, the call keeps no record.
The worker writes a change to the live gateway first and then every retired gateway the deployment
can still reach (`lifecycle.gateway_ids`), attempts them all even when one fails, and raises the first
error so the ask stays for its normal retry, which rewrites every gateway idempotently with no extra
timer or loop; a gateway that still holds an older credential is updated before traffic moves back.
The callback route writes only the live gateway, as before. A deleted person's switch is written
off. One switch covers SE, job and plugin keys. It is not on the key's metadata because
`/key/update` replaces a key's whole metadata and would wipe `ge_user_id` (probe 2026-11-10).

**Bucket and index** (`infra/litellm/gcp/call_records.tf`). Uniform access, public access prevention
and no `force_destroy`. While the retention file holds `null` the bucket has no lifecycle rule; with a
number of days it gets one Delete rule at that age (see the retention paragraph below). The gateway account holds `roles/storage.objectCreator` on
that bucket only, so it can add objects but never read or delete one. An `OBJECT_FINALIZE`
notification on `users/` (`JSON_API_V1`, which carries the object's metadata) publishes to
`<name>-call-records`, with one pull subscription per `event_deployments` entry, pulled by
`call_record_subscriber_members`. The worker's `GATEWAY_CALL_EVENTS` route
(`GE_WORKER_GATEWAY_CALLS_SUBSCRIPTION`) adds an eligible `gateway_call_records` row from the notice's metadata, size and creation time,
never reading the object body, with `on conflict do nothing` on `object_name`, and acks after
the insert and post-commit check. A notice with no valid creation time is stored without one and acked, because a redelivery repeats the same payload. With the subscription unset, records stay in GCS
unindexed. `GET /settings/gateway-calls/records` and `GET /settings/gateway-calls/sessions`
provide owner-scoped metadata reads (no admin bypass, `Cache-Control: private, no-store`,
immediately excluding rows covered by a caller's pending `gateway_call_deletions` cutoff or
account tombstone, and omitting raw GCS `object_name` paths). The Runs panel lists stored
summary rows from Zero, and opening a run reads its indexed call metadata from
`GET /settings/gateway-calls/records` filtered by `se_key_prefix` and `run_summary_id`
(woken by `gateway_calls:<user_id>` and `gateway_call_deletion:<user_id>`); no page reads request or response bodies yet.
Settings → Call records offers Delete saved call records, with a confirmation, disabled action
while pending, a completion status and request errors.
`POST /settings/gateway-calls/deletion` asks to remove the caller's objects created through the
request and returns the committed row's `generation`. `GET` reads the caller's latest status;
`generation` is null before any request. The owner's Zero query `gatewayCallDeletions.own` publishes
only `user_id`, `pending` and `generation`. The page keeps the greatest generation across POST,
GET and replica answers, including a settlement that arrives before POST returns. While
REST fallback is active (including the post-revocation check in ADR-0032), the owner-only
`gateway_call_deletion:<user_id>` live subject wakes the REST read on the
same transaction that changes the row. No polling or change to the recording switch is needed.
Account tombstones ask for every owned record to be removed. The worker checks each object's
original owner metadata because owner path sanitization can collide, deletes with a generation
precondition, and removes index rows only for objects confirmed absent. Absence is confirmed against one listing of the owner's prefix, with a per-name check only outside it. GCS keeps deleted objects
restorable for seven days after deletion, then permanently removes them. It checks only the rows the
request's cutoff covers or that lack a creation time (every row for an account deletion or a
request with no cutoff), and commits the removal of absent ones before the generation compare-and-set. When that compare-and-set finds a
newer request, the pass queues a fresh ask for it instead of failing, so repeating a request
mid-pass costs one more pass and never repeats the check across retained records. A missing bucket grant
or failed storage operation leaves the request pending, and so does an object with no owner metadata,
after the pass deletes every other object the owner is shown to own. A deletion
request queues a work row only when none waits for the same user, so repeating a request while
one waits adds no row and no wake. Each legacy insert lacking a creation time queues its own
backfill row: a pass reads its NULL rows once, so a row inserted mid-pass keeps an ask the drain
did not read. Record work and the `gateway_sync_asks` drain share one `drain_asks_by_subject`: each subject
settles in its own session, which deletes the ask ids it read only after the settle succeeds, so a
failure keeps them for the retry. The same queue carries private [workflow file
deletions](trace-data.md) (`[owner, workflow]`, STA-1207) and ended-run ATIF saves
(`[owner, workflow, run]`, STA-1144) as kind `workflow`, and the deletion of one run's files
(`[owner, workflow, lane, folder]`). The worker handles these
before opening the gateway bucket, even when call recording is unconfigured.

The index insert excludes a tombstoned owner and an object at or before its owner's deletion
cutoff. A notice lacking its creation time is still indexed. The post-commit check marks its owner's deletion request pending, and that pass deletes the object only if its GCS creation time is at or before the cutoff, then removes the row only if the object is gone. A post-commit check requeues a deletion that raced the insert; a generation compare-and-set
keeps that requeue from being cleared by an older cleanup; the
existing local reconcile recovers tombstoned owners with no request or surviving index rows and, when the
retention file sets a number of days, queues indexed objects by GCS creation time for expiry and removes their index rows after deletion.
A one-time worker pass backfills legacy index times from object metadata; failures retry with backoff.
The index-only expiry pass never sees an unindexed object, one whose notice was lost or any object on an install
with no subscription, so the bucket's lifecycle Delete rule expires those at the same age. A row stored without a creation
time, from a notice or a legacy worker, enqueues backfill. A later migration can make the
column NOT NULL after the backfill completes.

Retention is one value: `days` in `services/worker/src/ge_worker/call_record_retention.json` (30). The worker
reads it (`call_record_config.retention_days`; no environment variable sets it), and so does the lifecycle
rule in `call_records.tf`. Changing it reaches the worker at its next release. Deploy's gateway plan then refuses the
bucket change, so the gateway root is applied by hand (`okf/runbooks/platform-gateway-cloud-run.md`
section 1). `JobService.reconcile_gateway_call_records` skips queuing expiry asks when neither
`GE_WORKER_GATEWAY_CALLS_SUBSCRIPTION` nor `GE_WORKER_GATEWAY_CALLS_BUCKET` names the bucket, so workers and jobs
without a call-record bucket (`ge-billing`, local dev) still start. A first notice older than the configured cutoff
is indexed and queues expiry in the same transaction, so the object remains discoverable until
cleanup succeeds. A custom role (`geGatewayCallRecordDeletion`) grants the batch worker's service
account object list and delete on this bucket only. It is declared in `infra/gcpbatch/main.tf`
because Deploy's terraform job applies that root whole, while its gateway job applies only the
gateway's Cloud Run services. The merge's own release therefore applies the grant. Each work ask
opens its own Storage client as that account and closes it when the ask settles or fails, so its
sockets do not wait for garbage collection.

**Reading records.** Find a person's calls in `gateway_call_records` by `user_id`, `key_kind`, `se_key_prefix` (partial index `ix_gateway_call_records_user_se_key_started` on `(user_id, se_key_prefix, started_at)` where `se_key_prefix IS NOT NULL`), `run_summary_id` (partial index `ix_gateway_call_records_user_se_key_run_summary` on `(user_id, se_key_prefix, run_summary_id)` where `run_summary_id IS NOT NULL`, matched by `GET /settings/gateway-calls/records?se_key_prefix=...&run_summary_id=...`), `job_id`, `trial_id`, `saved_key`, `session`, `model`, `status`, `started_at` or index arrival `(created_at, object_name)` (concurrent index `ix_gateway_call_records_user_created_object`, migration `e4c81b9a2f07`, used by `GET /settings/gateway-calls/records` for keyset paging; live tailers pair `created_after` overlap reads with `call_id` deduplication so neither slow calls nor concurrent worker commits are skipped). Statement-level `AFTER INSERT`, `AFTER UPDATE` and `AFTER DELETE` triggers emit `ge_live_changes` notices for `gateway_calls:<user_id>` once per distinct affected owner per statement (ADR-0029; deletion requests hide rows on REST reads immediately and wake live streams when the worker deletes the rows). Each row also holds `trace_id`,
`traceparent`, `error_code`, `first_token_at`, `ended_at`, `duration_ms`, token counts
(`prompt_tokens`, `completion_tokens`, `cache_read_tokens`, `cache_write_tokens`) and `cost_usd`;
`object_name` is the object to fetch. Migration `9a3c7e51d2f4` added the nullable SE-key, trace,
timing, cache-token and error-code columns (`object_metadata` emits them from `owner.se_key`,
`ids`, `error.code`, top-level or `prompt_tokens_details` cache counts, and timestamps), and
`batch_events.py` indexes pre-rollout notices without those keys as NULL. Objects are written with
`Content-Encoding: gzip`, so `gcloud storage cat` and `cp` return plain JSON (GCS decompressive
transcoding) and a downloaded copy is read as JSON, not with `gzip.open`. The first records come from
PR 1745's release on 2026-11-11. An earlier call is only in LiteLLM's `LiteLLM_SpendLogs`, which keeps
usage and no bodies and stores `startTime` as UTC with no zone. On 2026-11-11 each of the 15 calls the
spend log held since the release had a record.

**Time to first token on the board (STA-121, ADR-0035).** The score drain's `_metric_values` asks
`services/gateway_ttft.trial_ttft` for the family's jobs. It reads `job_gateway_routes` by `job_id`
first, so a job with no gateway route reads no call record. For a routed job it reads the `key_kind =
'job'` records with `status = 'success'` whose `job_id` is the job's and whose `model` is the route's
`model` or its `deployment_alias`. `served_model` keeps LiteLLM's `model_group`, which is that
`deployment_alias` for an own-key login's call and for a self-hosted endpoint's call. On 2026-12-11, 33
of the 84 calls of the 3 routed benchmark jobs were stored under their route's `deployment_alias`, and
2 failed and 5 client-disconnected job-key calls had a `first_token_at`. Judge-route calls and calls to
any other model are left out. LiteLLM resolves a team's short model name to the routed model
or its deployment alias before it supplies `model_group` to the record callback.

PostgreSQL assigns a call to its named trial in the routed job, else to the one trial whose
agent window holds its start, ends included. The window is `harbor_payload.agent_execution`
or each agent-running step's window. In overlapping windows an unnamed call follows its session's
unambiguous calls when they all belong to one active trial. Untimed calls can establish or
contradict that ownership. The reader passes normalized windows and receives the exact p50 and
p90 of each trial's nonnegative delays in milliseconds, one result per measured trial. A trial with
no result here uses the session its CLI saved, when that has first-token times (ADR-0035).

The paired `(job_id, model)` lookup uses `ix_gateway_call_records_ttft` for successful job-key
calls with a start time and either a first token at or after that start or a nonempty session.
Migration `a512af7012c9` queues score refreshes for relevant INSERT and UPDATE statements. A
backfill can change first-token time, trial or route scope, while an object creation timestamp
edit leaves TTFT as it was. A duplicate finalize notice inserts no row and queues no refresh.
The score projector's start pass queues retained, attributable samples whose trial metrics
are absent, including samples collected before the upgrade.

**Front door.** It forwards `x-claude-code-session-id`, `x-claude-code-agent-id`,
`x-claude-code-parent-agent-id`, `session-id`, `thread-id`, `traceparent` and `baggage`, so the
records can group a session; `x-litellm-*` headers are still dropped. LiteLLM forwards a client's
`x-*` headers upstream, so `strip_provider_headers.py` removes the three `x-claude-code-*` ones
before the provider call; the record reads LiteLLM's own copy of the request headers.

**Rules this sets for users.** Every call a person makes through the gateway (SE key, job, judge or
plugin traffic on their keys) is kept with its full request and response unless they turn the
switch off. Turning it off stops recording once the worker has written the switch, and records
already kept stay. The bucket
is private and no page shows the full records yet. A body's `no-log: true` does not stop a record; the
switch is the one way. A provider key, an SE key, and any `api_key`, `api_base` or
`litellm_credential_name` a client puts in the body are never written into a record.

## Compute usage metering (2026-10-18)

`CostAttribution.compute_seconds` is gone: nothing wrote it, and compute is now recorded per attempt in the compute usage books (`compute-usage-metering.md`).

## Hosted team seat keys

[Hosted team admission](run-submission.md#seat-and-judge-credentials-2026-12-22-sta-1073)
writes a `plugin_run_gateway_routes` row for each seat whose binding's route is
`byok`: a saved key the gateway serves, or no saved key at all. A seat with none
([ADR-0082](../adrs/adr-0082-team-credentials.md#seats-with-no-saved-credential))
runs on the platform's own entry for the model, or on the entry of one of the
launcher's self-hosted models, which its row names in `deployment_alias`. Its row has
a NULL credential, secret reference and catalog time. Native keys, Gemini, sign-ins,
CLI proxies and scripts get no seat route.

`role_route_id(job_id, "seat/<seat_name>")` names the virtual key
(`ge-job-<route_id>`) and its vault reference. The key serves the binding's real model
name, which is what the agent's CLI sends ([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)).
A job launched for a hub, which translated the name, stored `ge-seat-<route_id>` instead,
and its key still serves that. The name maps to the private deployment for the
credential and upstream model, or to the row's entry for the model when the
seat has no saved key. A saved key's row stores the admitted rates, which can be unknown,
and the submitter pays through that key. A seat with no saved key stores none: the
worker reads its price at launch with `_resolve_team_route_pricing`.

`JobService.team_gateway_runtimes` locks the job, checks the workflow owner
and locks the routes for its BYOK bindings. It checks lane reachability, and
for a saved key the own-key switch, its owner, health and secret revision. It matches
the route, aliases, model and protocol to the binding. A missing, ended,
released or expired route cannot supply a key. A live token loads from the
vault. A fresh route gets a new key. The method returns each seat's alias
and runtime with its protocol and token rates after commit.

If activation or commit fails, the worker tries to revoke the keys it just
minted. It leaves adopted keys and the judge alone. If a revoke fails, the
worker rolls back and locks the affected roles again. It marks a route ended
and asks for cleanup if the route ID, gateway, key alias and secret reference
still match, the token is absent or the same, and the route is neither ended
nor released. Cleanup revokes by alias when the token never committed.
A newer token stays untouched. If the cleanup write also fails, the worker
logs the job ID and a key can remain live until alias recovery, the end of the
job or expiry.

The descriptor-based worker launch uses the same activation code in its
own transaction. It commits the judge work and the revocation check before
taking BYOK seat credential locks. After runner preparation it locks the job,
checks ownership and stop intent, activates seats and builds
`JobSpec.team_roles`. Cancellation or failure before commit uses the cleanup
above. Once committed, the routes belong to the job through submission.
The [pause hand-back](../runbooks/worker-loop.md) clears the token and mint
time on open seat routes so a later launch can replace an expired key.

Seat keys end with their job. `job_owned_role` in
`gateway_cleanup_predicates.py` names the roles a job owns: `judge` and any
role under `seat/`. When the job settles, the worker marks each of these routes
ended, then tries to revoke each key on its own. A route with no recorded token
is released by its alias, which covers a key minted just before a commit was
lost. A refused revoke logs a warning and leaves the route unreleased. The
release step then retries every unreleased judge and seat route, with or without
a recorded token. With no gateway manager it counts only routes with a minted
key. From the sixth try it logs one ERROR naming the roles still unreleased
(`escalate_stuck_release`). The
[cleanup pass](temporal-orchestration.md#gateway-cleanup) ends the routes of a
finished job whose finish step never ran. Both updates lock the rows by run and
role, the order activation uses. While the job runs, a seat's key goes only if
its activation fails or it expires.

A team launch or agent retry holds the admission lock of each saved key its
BYOK seats use, shared and before its first write, and refuses a key that is no
longer usable. A group retry takes its jobs' keys in job order, so with the
exclusive lock two retries on the same two keys could deadlock (PR 4645). Revoking
the key later asks the active job to cancel.
The other seats' keys and the judge's stay live until the job settles.

At settlement `_terminal_usage` adds up the seat keys' spend logs. The sum fills
the cost and tokens a trial's result left empty, and names the job's serving
providers. It is taken only when every seat that runs a model has a gateway
route and every log was read. Otherwise the agent reading is unknown, because
the gateway sees only part of the team's calls: a partial sum would read as the
full cost, and zero gateway calls as a team that never called a model. The
result's own figures still count. A mixed team that writes no result therefore
loses the spend its BYOK seats made. The judge's spend stays in
`judge_cost_usd`.

## Multi-agent team gateway bridge (2026-12-08, STA-571)

Multi-agent `team-agent` trials route every agent model call through the hub container's `multi_agent_harness.proxy.server`, which forwards to GE's LiteLLM runtime gateway using the job's virtual key:

- **Short-model alias (`GatewayRouteRequest.aliases`, `LiteLlmProxyClient.mint_virtual_key`, `JobService._gateway_runtime`):** Upstream `multi-agent-harness` passes `model.split("/")[-1]` (`roster.py:42`) on the wire. For team jobs, the worker adds `{short_model: admitted_model}` to `GatewayRouteRequest.aliases`, `LiteLlmRouteLifecycle.prepare()` merges those aliases with any own-key `deployment_alias`, and `mint_virtual_key()` allows only the resolved model on `/key/generate`. The short and full names both resolve to that model. Both `GatewayRouteRequest.__post_init__` and `mint_scoped_key` reject reserved LiteLLM wildcard names (`RESERVED_LITELLM_MODEL_ALIASES`: `all-proxy-models`, `all-team-models`, `no-default-models`, `*`) so a self-hosted model ID can never mint an all-model key.
- **Budgets and pricing overlay (`GatewayRuntime`, `JobService._gateway_runtime`):** `GatewayRuntime` carries optional `budget_usd`, `agent_budget_usd`, and `model_pricing` (JSON-serialized across `SecretPayload.gateway_runtime` with finite numeric validation). The worker sets `budget_usd` and `agent_budget_usd` only when explicitly specified in `environment.kwargs` (omitting `budget_usd` leaves upstream `TeamEnvironment`'s `$5` default rather than capping at `job.estimated_usd`), and resolves `model_pricing` from the route's stored per-token rates, `0.0/0.0` for `:free` and self-hosted routes, or the provider catalog (`self._model_catalogs.catalog(provider.id)`) for paid platform-funded routes so the hub proxy writes `proxy-usage.jsonl` and enforces `PROXY_BUDGET_USD` / `PROXY_AGENT_BUDGET_USD` with 429 `x-should-retry: false`.
- **Hub-only key isolation (`LocalHarborRunner._credential_channels`, `LocalHarborRunner._render_config`, `GeTeamEnvironment`):** For team jobs, `LocalHarborRunner` writes `GatewayRuntime` to `job_dir/secrets/team-gateway.json` (`0600`, `O_CREAT|O_EXCL|O_NOFOLLOW`, retained across multi-trial runs and wiped by `discard_secrets`), passes only `ge_gateway_file` in `environment.kwargs`, omits `GatewayRuntime.key` from `agent_env`, non-gateway `verifier_env`, `_child_env`, and `job.yaml`, resolves setup hosts via `team_inner_harness(agent)`, and omits `hosts.inference` from `agent["extra_allowed_hosts"]` so agents cannot dial GE's gateway directly. `GeTeamEnvironment` reads `ge_gateway_file` via `O_NOFOLLOW`, injects the upstream via a coroutine-scoped `ContextVar` around `multi_agent_harness.harbor.upstream.resolve` (zero `os.environ` writes), and locks `/run/multi-agent-harness/*` (`proxy.env`) to `0600 root:root` on the hub while agents receive only per-agent opaque tokens (`multi-agent-harness-...`).
- **Inner-harness surface parity:** Gateway channel planning (`_gateway_delivery`, `_gateway_harnesses`) supports both `codex` (OpenAI surface) and `claude-code` (Anthropic surface). `antigravity` is intentionally unsupported on the team gateway path because upstream `multi-agent-harness`'s `antigravity` adapter speaks Gemini `/v1beta/models`, whereas GE's platform gateway exposes OpenAI and Anthropic surfaces only (`provider_support.py:1198-1200, 1226-1228`).
