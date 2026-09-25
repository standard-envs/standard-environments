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
timestamp: "2026-09-25T15:40:00Z"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - resource: "packages/ge-core/src/ge_core/adapters/cheaperinference_sync.py"
  - resource: "packages/ge-core/src/ge_core/adapters/cheaperinference_sync_cli.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_sync.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_sync_cli.py"
  - resource: "packages/ge-core/src/ge_core/models/platform_gateway_providers.py"
  - resource: "packages/ge-core/src/ge_core/models/model_providers.py"
  - resource: "packages/ge-core/src/ge_core/models/credential.py"
  - resource: "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "services/api/src/ge_api/db/gateway_routes_sql.py"
  - resource: "services/api/migrations/versions/20260922_460_deepseek_provider.py"
  - resource: "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - resource: "infra/litellm/gcp/main.tf"
verified:
  by: "credential-edit"
  at: "2026-09-25T15:40:00Z"
  details: "PR 497 review round 7: DirectOpenRouterGateway prunes lapsed _retry_at deadlines when it records a 429, so per-secret keys cannot accumulate deadlines; provider_http_catalogs is already capped by _MAX_CREDENTIAL_CACHE_ENTRIES (256). Re-read against both adapters."
  method: "credential edit round 7: one sentence on retry-deadline pruning. Earlier: Credential edit: a credential's cached catalog is now keyed on its secret ref as well as its id in provider_http_catalogs.py and direct_openrouter_gateway.py, because the settings Edit replaces a key under the same credential id; a replaced key misses the old key's listing and its cached failure. Re-read against both adapters; ge-core catalog and OpenRouter suites 57 passed, ruff and mypy clean. Earlier: credential edit: one paragraph on the per-secret cache key added after the listing-adapter paragraph. Earlier: PR 473 review follow-up made completed-result projection validate the retained agent and verifier runtime channels from the existing GatewayChannel registry, including custom API-key names, base URLs, fixed extra env, and nested fixed agent kwargs. Those deterministic route injections are excluded from evaluation identity only after exact validation; contributor additions or mutations remain unresolved. The credential.py change only centralizes non-gateway OAuth file materialization metadata. Re-read against gateway_route.py, provider_support.py, evaluation_config.py, credential.py, and local_runner.py; make check passed 8286 Python tests and 1799 web tests plus the production build. Earlier: ticket 488 (2026-09-23): a gateway-served API-key row lists a caller's own account through GatewayCatalogSource.list_account_models, the openrouter row names API keys as its catalog kind, and a row with no catalog kind for a credential answers listing_unsupported; read against adapters/model_catalogs.py, models/model_providers.py, ports/model_gateway.py. Earlier: ticket 441 (2026-09-23): new paragraph after the platform-catalog sync paragraph: the judge picker lists the synced platform rows for a gateway-billed judge without fetching the caller's account catalog, and judge_billed_by_platform_gateway in model_providers.py is the one predicate the picker and jobs.py's _billed_gateway_judge both read. Re-read against routers/judges.py, services/model_catalogs.py, model_providers.py and jobs.py. Earlier: PR 480 round 4 (2026-09-23): the per-million conversion shifts the exponent exactly instead of dividing, so a quote past the 28-digit context is not rounded before the bound; re-read against _per_token. Earlier: PR 480 round 3 (2026-09-23): one quantizer, bound_price in ports/model_gateway.py, serves both the CheaperInference and the OpenRouter adapters; re-read against both _per_token and _rate. Earlier: PR 480 round 2 (2026-09-23): the padded-price bound rounds up (ROUND_CEILING); sentence added; re-read against cheaperinference_catalog._per_token; catalog suites green (55). Earlier: ticket 481 (2026-09-23): per-token prices are quantized to PRICE_FRACTIONAL_DIGITS when the provider pads past it; read against cheaperinference_catalog.py _per_token and model_gateway.py ModelPrice. Earlier: PR 476 review round 5 (2026-09-22): live probes derive from the provider row's api_base/catalog_path; the OpenAI-compatible catalog refuses a secret-reflecting listing; the sync's pricing_checked_at is the bounded observation (static_price_observed_at); re-read against live_probe.py, provider_http_catalogs.py, provider_sync.py and cheaperinference_catalog.py. Earlier: PR 476 review round 3 (2026-09-22): live_probe.py now derives a bearer catalog probe per LITELLM_BYOK row (DeepSeek included) from the gateway table; migration 460a1b2c3d4e's downgrade refuses while DeepSeek credentials exist; the deepseek gateway row is shared_with_openrouter so a bare `deepseek/<model>` on the platform route keeps its OpenRouter meaning; re-read against live_probe.py, the migration, platform_gateway_providers.py, jobs.py and model_gateway.py. Earlier: PR 476 review round 2 (2026-09-22): `catalog_path` documented as required alongside `api_base` for the OpenAI-compatible adapter (CodeRabbit); re-read against `http_catalog_adapter`. Earlier: PR 476 review (2026-09-22): the 460 paragraph now says a static price is re-attested only within STATIC_PRICE_MAX_AGE of its verified_on, unpriced models are not listed, and the sync stamps pricing_checked_at and refuses an empty listing; re-read against provider_http_catalogs.py and provider_sync.py. Earlier: ticket 460 lane: DeepSeek's row now carries the two models its live /models listed on 2026-09-22 (deepseek-flash, deepseek-v4-pro) at published peak prices; OpenAICompatibleModelsCatalog replaces DeepSeekModelsCatalog and prices listed models from the row; registration, env_for, admission (_litellm_byok_intent), the worker's upstream api_base and ingest identity, the roster and retries all read the credential's LITELLM_BYOK row instead of naming CheaperInference; migration 460a1b2c3d4e adds 'deepseek' to credential_provider and renders ck_job_gateway_routes_funding_route_coherent from db/gateway_routes_sql.py. The paragraph saying DeepSeek could not be stored, had None prices and an unverified shape was replaced. Read against model_providers.py, provider_http_catalogs.py, credentials.py, jobs.py, worker service.py and the migration. Earlier: ticket 460: added a `deepseek` ModelProvider/PlatformGatewayProvider row beside CheaperInference, generalized env_for's LITELLM_BYOK refusal to a frozenset membership test, and generalized the sync into provider_sync.py's sync_provider_catalog (CheaperInference's own path byte-for-byte unchanged, proved by a snapshot test); DeepSeek's catalog reuses OpenAIModelsCatalog's list-shape parser (provider_http_catalogs.py); DeepSeek is run-surface only (a JUDGE row needs a job_env CHECK migration, out of scope) and not yet DB-registrable (user_credentials.provider is a native Postgres enum needing an ALTER TYPE migration this ticket did not write, per its own STOP instruction); api_base/catalog_path/list shape and prices are UNVERIFIED live/placeholder. ge-core model-providers/credential/platform-gateway-providers/provider-http-catalogs/provider-sync/cheaperinference-sync suites (132) and services/api credentials/credential-models/agents-roster/judges/jobs/run-groups/harness-route-matrix/roster-payload/enumeration-credential/openrouter-models/cli-credentials/settings/job-env/job-result-model-identity/attempt-outcome-ingest/migrations suites green, ruff and mypy clean, OpenAPI regenerated (new deepseek enum value). Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): Ticket 461 (2026-09-22): the virtual key's `max_budget` is the submitter's own `users.max_spend_per_run_usd` (Settings, `PUT /settings/spend-limit`) or absent when they set none; the launch estimate no longer caps the key. Read against `jobs.py` `route_row`, `litellm_proxy.py` `mint_scoped_key` and the 461 migration. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: ticket 462 (2026-09-22): re-read against the same model-provider files -- agy's catalog now enumerates live via a CLI adapter, the same shape as codex; this note describes the LiteLLM platform gateway and CheaperInference sync, neither of which agy's row touches (agy is a subscription-CLI row, not a gateway-routed one). merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): Ticket 461 (2026-09-22): the virtual key's `max_budget` is the submitter's own `users.max_spend_per_run_usd` (Settings, `PUT /settings/spend-limit`) or absent when they set none; the launch estimate no longer caps the key. Read against `jobs.py` `route_row`, `litellm_proxy.py` `mint_scoped_key` and the 461 migration. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier: PR 473 review follow-up made completed-result projection validate the retained agent and verifier runtime channels from the existing GatewayChannel registry, including custom API-key names, base URLs, fixed extra env, and nested fixed agent kwargs. Those deterministic route injections are excluded from evaluation identity only after exact validation; contributor additions or mutations remain unresolved. The credential.py change only centralizes non-gateway OAuth file materialization metadata. Re-read against gateway_route.py, provider_support.py, evaluation_config.py, credential.py, and local_runner.py; make check passed 8286 Python tests and 1799 web tests plus the production build. Earlier: Runner code per job (2026-09-23): the per-task source build sentence no longer says source_build_protocol is in the runner compatibility hash; the manifest reaches the VM in the job's ge-core wheel; re-read against manifest.py and runner_contract.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: ticket 488 (2026-09-23): a gateway-served API-key row lists a caller's own account through GatewayCatalogSource.list_account_models, the openrouter row names API keys as its catalog kind, and a row with no catalog kind for a credential answers listing_unsupported; read against adapters/model_catalogs.py, models/model_providers.py, ports/model_gateway.py. Earlier: ticket 441 (2026-09-23): new paragraph after the platform-catalog sync paragraph: the judge picker lists the synced platform rows for a gateway-billed judge without fetching the caller's account catalog, and judge_billed_by_platform_gateway in model_providers.py is the one predicate the picker and jobs.py's _billed_gateway_judge both read. Re-read against routers/judges.py, services/model_catalogs.py, model_providers.py and jobs.py. Earlier: PR 480 round 4 (2026-09-23): the per-million conversion shifts the exponent exactly instead of dividing, so a quote past the 28-digit context is not rounded before the bound; re-read against _per_token. Earlier: PR 480 round 3 (2026-09-23): one quantizer, bound_price in ports/model_gateway.py, serves both the CheaperInference and the OpenRouter adapters; re-read against both _per_token and _rate. Earlier: PR 480 round 2 (2026-09-23): the padded-price bound rounds up (ROUND_CEILING); sentence added; re-read against cheaperinference_catalog._per_token; catalog suites green (55). Earlier: ticket 481 (2026-09-23): per-token prices are quantized to PRICE_FRACTIONAL_DIGITS when the provider pads past it; read against cheaperinference_catalog.py _per_token and model_gateway.py ModelPrice. Earlier: PR 476 review round 5 (2026-09-22): live probes derive from the provider row's api_base/catalog_path; the OpenAI-compatible catalog refuses a secret-reflecting listing; the sync's pricing_checked_at is the bounded observation (static_price_observed_at); re-read against live_probe.py, provider_http_catalogs.py, provider_sync.py and cheaperinference_catalog.py. Earlier: PR 476 review round 3 (2026-09-22): live_probe.py now derives a bearer catalog probe per LITELLM_BYOK row (DeepSeek included) from the gateway table; migration 460a1b2c3d4e's downgrade refuses while DeepSeek credentials exist; the deepseek gateway row is shared_with_openrouter so a bare `deepseek/<model>` on the platform route keeps its OpenRouter meaning; re-read against live_probe.py, the migration, platform_gateway_providers.py, jobs.py and model_gateway.py. Earlier: PR 476 review round 2 (2026-09-22): `catalog_path` documented as required alongside `api_base` for the OpenAI-compatible adapter (CodeRabbit); re-read against `http_catalog_adapter`. Earlier: PR 476 review (2026-09-22): the 460 paragraph now says a static price is re-attested only within STATIC_PRICE_MAX_AGE of its verified_on, unpriced models are not listed, and the sync stamps pricing_checked_at and refuses an empty listing; re-read against provider_http_catalogs.py and provider_sync.py. Earlier: ticket 460 lane: DeepSeek's row now carries the two models its live /models listed on 2026-09-22 (deepseek-flash, deepseek-v4-pro) at published peak prices; OpenAICompatibleModelsCatalog replaces DeepSeekModelsCatalog and prices listed models from the row; registration, env_for, admission (_litellm_byok_intent), the worker's upstream api_base and ingest identity, the roster and retries all read the credential's LITELLM_BYOK row instead of naming CheaperInference; migration 460a1b2c3d4e adds 'deepseek' to credential_provider and renders ck_job_gateway_routes_funding_route_coherent from db/gateway_routes_sql.py. The paragraph saying DeepSeek could not be stored, had None prices and an unverified shape was replaced. Read against model_providers.py, provider_http_catalogs.py, credentials.py, jobs.py, worker service.py and the migration. Earlier: ticket 460: added a `deepseek` ModelProvider/PlatformGatewayProvider row beside CheaperInference, generalized env_for's LITELLM_BYOK refusal to a frozenset membership test, and generalized the sync into provider_sync.py's sync_provider_catalog (CheaperInference's own path byte-for-byte unchanged, proved by a snapshot test); DeepSeek's catalog reuses OpenAIModelsCatalog's list-shape parser (provider_http_catalogs.py); DeepSeek is run-surface only (a JUDGE row needs a job_env CHECK migration, out of scope) and not yet DB-registrable (user_credentials.provider is a native Postgres enum needing an ALTER TYPE migration this ticket did not write, per its own STOP instruction); api_base/catalog_path/list shape and prices are UNVERIFIED live/placeholder. ge-core model-providers/credential/platform-gateway-providers/provider-http-catalogs/provider-sync/cheaperinference-sync suites (132) and services/api credentials/credential-models/agents-roster/judges/jobs/run-groups/harness-route-matrix/roster-payload/enumeration-credential/openrouter-models/cli-credentials/settings/job-env/job-result-model-identity/attempt-outcome-ingest/migrations suites green, ruff and mypy clean, OpenAPI regenerated (new deepseek enum value). Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): Ticket 461 (2026-09-22): the virtual key's `max_budget` is the submitter's own `users.max_spend_per_run_usd` (Settings, `PUT /settings/spend-limit`) or absent when they set none; the launch estimate no longer caps the key. Read against `jobs.py` `route_row`, `litellm_proxy.py` `mint_scoped_key` and the 461 migration. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): ticket 472 (2026-09-22): service.py changed only in `_recheck_image_publish` (the publish ceiling is applied after the poll, to an in-flight publish only); re-read this note's mapped sections against that change, nothing it documents is affected. Earlier: ticket 462 (2026-09-22): re-read against the same model-provider files -- agy's catalog now enumerates live via a CLI adapter, the same shape as codex; this note describes the LiteLLM platform gateway and CheaperInference sync, neither of which agy's row touches (agy is a subscription-CLI row, not a gateway-routed one). merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths. Earlier (main): Ticket 461 (2026-09-22): the virtual key's `max_budget` is the submitter's own `users.max_spend_per_run_usd` (Settings, `PUT /settings/spend-limit`) or absent when they set none; the launch estimate no longer caps the key. Read against `jobs.py` `route_row`, `litellm_proxy.py` `mint_scoped_key` and the 461 migration. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: service.py's only change here is a new pre-claim Studio-load-failure handler in the tick loop; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: PR 412 r1: CatalogModel gained an additive provider field (registry id) stamped by the LiteLLM platform catalog (provider.id), the OpenRouter public catalog ('openrouter') and the CheaperInference BYOK catalog ('cheaperinference'); the launcher labels and groups by it instead of parsing harbor_model_name; routing, admission and key handling unchanged (core adapter suites 126 green, roster suite 70 green); then as before: PR 398 r3: GatewayChannel.reported_providers admits a null provider for a verbatim slash-free self-hosted alias (kimi-code live smoke, test red then green); then as before: PR 391 r2: codex catalog composite rules; CLI readers share a bounded reaper; then as before: PR 391 r1: codex catalog composite filter + CLI reader cancellation cleanup; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR361 live verification: disabling the Cloud Run invoker IAM check made the runtime facade publicly reachable while its route allowlist continued to reject management paths."
  status: pass
stale_after: "2027-09-03"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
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
  - "packages/ge-core/src/ge_core/models/model_*.py"
  - "infra/litellm/gcp/**"
---

# Platform Gateway Architecture

The platform gateway is a LiteLLM proxy that turns operator upstream provider
credentials (OpenRouter, CheaperInference and DeepSeek today, plus self-hosted servers through the relay) into one
budgeted virtual key per job. This document is about the addresses: who dials
the gateway, from where, and what happens when a lane cannot.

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

## Two addresses, one gateway

| Address | Who dials it | Setting |
| --- | --- | --- |
| Control plane | API (harness admission, endpoint registration) and worker (mint, read, revoke keys) | `GE_METER__LITELLM_BASE_URL` + `GE_METER__LITELLM_MASTER_KEY` |
| Runtime | The agent and judge processes inside the sandbox | `GE_METER__LITELLM_RUNTIME_BASE_URL`, per lane `GE_METER__LITELLM_RUNTIME_BASE_URLS` |

Both are validated as bare http(s) origins (`validated_runtime_base_url`).
In Cloud Run they are different origins. The management origin requires an
audience-bound IAM token in `X-Serverless-Authorization` plus the LiteLLM
master key in `Authorization`. The public runtime facade has no secrets or
database access and forwards only explicit inference routes, preserving the
job virtual key in `Authorization`. Its Cloud Run service disables the platform
invoker IAM check because organization policy made an `allUsers` binding alone
insufficient for public reachability. They can be the same only locally: the laptop
reaches it at `127.0.0.1:4000`, a Docker Desktop container at
`host.docker.internal:4000`, and a GCP Batch VM not at all.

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
| Submit (`resolve_sandbox`, `resolve_run_group_sandboxes`, `gateway="litellm"`) | gcpbatch selection with an unreachable host | `JobSubmissionRefused("gcpbatch refused at submit: gateway address … is not reachable from GCP Batch VMs; set GE_METER__LITELLM_RUNTIME_BASE_URLS for gcpbatch")` |
| Claim (`JobService._gateway_runtime`, any non-docker lane) | same, before a key is minted | `GatewayUnreachableFromLane` → `fail_unstarted_launch(failure_reason="environment_configuration", failure_retryable=False)` |

The claim-time check exists because retries clone the source job's environment
and gateway route without passing through submit.

## Deployment (ADR-0007)

```
                     +-------------------------------+
  laptop API/worker  |  Cloud Run  ge-litellm-<env>  |   Cloud SQL Postgres 16
  ------------------>|  litellm-database v1.97.0     |-->  keys, budgets, spend,
  docker containers  |  min 1 instance, 2 GiB        |   registered models
  ------------------>|  /config/config.yaml (secret)  |
  GCP Batch VMs      |  LITELLM_MASTER_KEY, DATABASE_URL, provider API keys
  (Cloud NAT egress) |    from Secret Manager         |
  ------------------>+-------------------------------+
```

## Provider registry and database catalog

`platform_gateway_providers.py` owns the provider namespace, upstream OpenAI-
compatible origin, key environment name, and catalog path. OpenRouter retains
its wildcard route. CheaperInference is represented by exact LiteLLM database
rows named `cheaperinference/<model>` whose upstream is `openai/<model>` at
`https://api.cheaperinference.com/v1`. The rows store
`os.environ/CI_API_KEY`, never the credential value. Every per-token price is
bounded to the route columns' scale (`PRICE_FRACTIONAL_DIGITS`, 18, in
`ports/model_gateway.py`): the provider began padding prices to 24 fractional
digits on 2026-09-23, which the per-million division pushed to 30 and the
`ModelPrice` validator refused, failing every scheduled sync (481). The bound is one
function, `bound_price` beside `PRICE_FRACTIONAL_DIGITS`, rounding up (`ROUND_CEILING`), and
both the CheaperInference and the OpenRouter adapters call it, so a stored price never
undercounts the quoted one and a paid model cannot round to free. The per-million
conversion moves the exponent exactly (no division), so the bound sees every quoted digit;
a quote too wide for the decimal context is refused as invalid.

`sync_cheaperinference.py` validates the bounded provider catalog, upserts text
chat models, and retires only stale rows tagged
`ge_platform_provider=cheaperinference`. The API reads those tagged rows for
the gateway-proven roster; a provider-qualified model remains unambiguous at
job admission and is forwarded through the same per-job virtual key. A catalog
with no usable models fails before gateway writes so a transient empty response
cannot erase the retained roster. Display names use the model ID rather than
provider-authored labels, and the decoded response is rejected if any field
reflects the known operator key.
The judge picker (`GET /judges/models`) lists these same tagged rows for a
gateway-billed judge row and, since ticket 441, never fetches the caller's
own account catalog for it. `judge_billed_by_platform_gateway`
(`model_providers.py`) is the one predicate for "the platform pays for this
judge", read by the picker and by job admission.

CheaperInference also has a user-funded route. An authenticated user registers an
API key in Stored Credentials; the credential-scoped `/v1/models` response is
normalized by the same bounded parser as the platform sync. Admission freezes the
selected canonical model, observed input/output/cache prices, credential UUID,
and one deterministic opaque deployment alias on `job_gateway_routes`. The worker resolves the upstream
key only while preparing the run, creates one transient LiteLLM model registration
and one virtual key capped only by the submitter's own per-run spend limit (461; none
by default), and gives Harbor only that virtual key, gateway
URL, and opaque alias. Terminal ingest maps the alias back to
`cheaperinference/<model>` and exact-scrubs both provider and virtual keys before
retaining evidence. Cleanup revokes the key, deletes the transient model and GE
secret, and remains sweepable after partial failure. Failed preparation attempts
virtual-key and model cleanup independently so one unavailable LiteLLM cleanup
endpoint cannot suppress the other. Terminal release has the same independence:
a key-revocation failure still attempts transient model deletion while preserving
the original error for the durable cleanup retry loop.
**460: the user-funded route belongs to a `LITELLM_BYOK` provider row, not to
CheaperInference.** `ModelProvider` (`model_providers.py`) carries `api_base`,
`catalog_path`, `litellm_provider` and `static_prices`. DeepSeek is the second
such row: `https://api.deepseek.com`, `/models`, litellm's native `deepseek`
provider, and two models recorded live on 2026-09-22 (`deepseek-flash`,
`deepseek-v4-pro`) priced at DeepSeek's published peak rates, since its
`/models` lists no prices. `OpenAICompatibleModelsCatalog`
(`provider_http_catalogs.py`) lists any such row: it reads each entry's `name`,
`effort.supported_levels`, context window and modalities, and prices a listed
model from the row. Each `ProviderPrice` carries `verified_on`, the day the
vendor's page was read: within `STATIC_PRICE_MAX_AGE` (30 days) of it the price is stamped
with the listing's time, so the 24-hour admission freshness rule applies
unchanged; past it the price keeps its verified day and admission refuses the
model until the row is re-verified (PR 476 review). A row that prices its
models lists only the ones it prices, so nothing selectable is unlaunchable.
`provider_sync.py` stamps each registration's `pricing_checked_at` and
`pricing_version` from the same day, and refuses an empty or wholly unpriced
listing before retiring anything, as the CheaperInference sync does.
`http_catalog_adapter` picks it for any `LITELLM_BYOK` row that names both
`api_base` and `catalog_path` and has no adapter of its own; a row missing either
gets no listing adapter at all. A gateway-served API-key row (OpenRouter) lists a caller's
own account through `GatewayCatalogSource.list_account_models`, which forces the caller's
key over the shared anonymous catalog; the `openrouter` row names API keys as its catalog
kind so `provider_for_credential` finds it (488). A row that names no catalog kind for a
credential answers `listing_unsupported`, not `provider_unavailable`, so the launcher can
tell "cannot list" from "provider down".

A credential's cached listing is keyed on its secret reference as well as its
id, in both `provider_http_catalogs.py` and `direct_openrouter_gateway.py`. The
settings Edit replaces a key under the same credential id, so a replaced key
misses the old key's listing and any failure cached for it. Because each edit
is a new key, the OpenRouter gateway drops lapsed 429 retry deadlines whenever
it sets one, and the provider cache stays capped at 256 entries.

Every site that named CheaperInference now reads the credential's row:
registration probes the row's live catalog; `env_for` refuses the raw key for
every provider whose keyed rows are all `LITELLM_BYOK`
(`gateway_only_credential_providers`); admission (`_litellm_byok_intent` in
`jobs.py`) takes the row's harbor prefix and catalog and freezes the listed
model's price; the worker registers the transient deployment at the row's
`api_base` with upstream `<litellm_provider or openai>/<model>`, and maps the
alias back to `<harbor prefix>/<model>` at ingest. The funding-route CHECK on
`job_gateway_routes` names every gateway-only provider; its text renders from
the provider table (`db/gateway_routes_sql.py`) and migration `460a1b2c3d4e`
pastes it, adding `deepseek` to `credential_provider`; its downgrade refuses
while DeepSeek credentials exist, as 118's does for OpenRouter. The
`GE_CHEAPERINFERENCE_BYOK_ENABLED` switch gates every such row. The credential
preflight (`live_probe.py`) derives one bearer probe per `LITELLM_BYOK` row from
the row's own `api_base` and `catalog_path`, so a key the vendor revoked is
refused before a VM is spent, for DeepSeek exactly as for CheaperInference.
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
registration is therefore not selectable by bare id; none is wired. DeepSeek is
run-surface only: a judge row also needs a `job_env` SQL shape and migration.
`provider_sync.py` registers platform-funded rows the same way, skipping a model
the row does not price.

Locally invalid short keys are rejected by the scrubber shape rule before any
provider request. Provider failures retain the bounded failure-cache TTL even for
paid-admission callers, preventing a serialized retry storm during an outage.
Registration checks an existing credential fingerprint before provider I/O,
coalesces repeated validation per tenant and key for 15 seconds, permits only one
validation at a time per tenant, and caps process-wide provider validation at four
concurrent requests.
Credential revocation refreshes the locked row before its idempotency check so a
concurrent completed revoke never repeats secret deletion.

The transient model registration carries every available cache-read and
cache-creation token rate. Admission budgets the conservative highest applicable
normal/cache input rate plus the output rate; cache prices remain optional because
not every provider model publishes them.
Paid admission bypasses the normal seven-day display cache once any retained
CheaperInference price exceeds its 24-hour proof window and refreshes the
credential-scoped catalog before deciding whether to accept the job.
Provider price timestamps without an explicit timezone are rejected rather than
reinterpreted as UTC. Submission and revocation share a credential-scoped
transaction lock: submission revalidates health while holding it, and revocation
cannot snapshot active routes until a concurrent route insert is committed.
Every worker launch attempt rechecks the containment switch and retained price
timestamp, including retries that already hold a LiteLLM token. An expired
snapshot is refused before the upstream key is resolved or a runner is submitted.

Platform and BYOK rows are separate funding choices even when their canonical
model matches. Every runnable CheaperInference credential produces its own labeled
route and credential-scoped catalog so the user can select any stored key, not only
a designated default. If more than one key can fund a model and the platform route
is absent, the launch UI clears any prior route and requires an explicit matching
credential instead of silently falling back. A user-funded route is offered only to harnesses with retained
LiteLLM delivery proof. Automatic replacement retries are refused because they
would reuse a stale credential catalog and price snapshot; a new user submission
performs fresh admission.

An identical active-job submission is not a replacement retry. It rehydrates
the retained gateway alias, upstream model, credential UUID, prices, and catalog
provenance before contacting the provider, then runs the ordinary full intent
comparison. A temporary catalog outage therefore cannot hide the already-active
job, while any changed request is still refused as incompatible. The active row
is looked up again under the submission lock; if it changed while admission was
running, the gateway intent is rehydrated from that locked result or receives a
new job-scoped alias. Replayed prices must also pass the normal age/skew predicate.
New work
requires a credential-scoped price timestamp within the same 24-hour age and
five-minute future-skew bounds used by the platform catalog.

Terminal ingest rewrites both the opaque alias and its provider identity to the
canonical CheaperInference values. Recursive result rewriting rejects mapping-key
collisions instead of silently discarding one value after alias canonicalization.

The worker rechecks durable cancellation immediately after the prepared route and
log-redaction context are committed and before `runner.submit`. A request that
lands in that window releases the virtual key and transient model and terminalizes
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

Terraform root: `infra/litellm/gcp`, state prefix `litellm` in the shared
`<project>-tfstate` bucket. The service account can read exactly the five
secrets and connect to the one instance. Ingress is public; authorization is
LiteLLM's key check. Sizing facts from the first apply: the container needs more
than 1 GiB at startup (Prisma client generation), the Cloud SQL API defaults to
the Enterprise Plus edition which rejects `db-f1-micro`, and Cloud Run resolves
image digests against Artifact Registry, not the digest Docker reports locally
after a cross-registry push.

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
backup/PITR and encryption-key restore rehearsal; the existing operator-funded
canary does not satisfy that user-key custody gate.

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

AWS task-bound image sizing and managed-bridge validation do not alter gateway
host validation, frozen runtime origins, or virtual-key allocation and revocation.
Task-authored Compose network overrides now refuse before direct Harbor startup,
including for source-build tasks. This validates Compose configuration; it does
not establish BuildKit metadata isolation or a new gateway deployment.

## Immutable source dependencies (GE-265B)

Source protocol version 3 participates in the compatibility hash. Task-image
approvals are non-secret manifest data, validated before image staging; gateway
credentials remain outside dependency evidence.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

Protocol 3 is the default for new phase manifests; readers also accept protocols 1 and 2 for shared-image jobs already in flight. This preserves the frozen protocol when workers attach agent output instead of breaking durable grader transitions.


## Isolated source-build networking (GE-265A)

Source-build protocol 3 adds mandatory build-network enforcement to the immutable dependency contract. The compatibility hash refuses older runners. Runtime gateway authorization remains separate: build permissions admit exact public HTTP/HTTPS destinations through the owned proxy, never model or judge credentials.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS and local authentication behavior remains unchanged.
