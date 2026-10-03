---
type: schema
title: "Schema: Agent Roster and Harness Interface Contract"
description: "JSON contract and Pydantic schema for the /agents endpoint response, harness metadata, and model route capabilities."
resource: "packages/ge-core/src/ge_core/models/agent_roster.py"
tags:
  - schema
  - agent-roster
  - harbor-harness
  - provider-routes
  - api-contract
timestamp: "2026-10-02T12:00:00Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "services/api/openapi.json"
  - "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/agents.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - "packages/ge-core/src/ge_core/models/platform_gateway_providers.py"
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-02T12:00:00Z"
  method: "Stored CLI lists, launcher (2026-10-02): the stored-lists section adds listed_release; read against agent-selector.tsx (pickHarness, the card's listedElsewhere and stall), harness-versions.ts (catalogIsListing, listingStalledMessage, cardRowKey), hooks.ts usePickerRoster, client.ts and agents.py listed_release."
  details: "Earlier: Stored CLI lists, readers (2026-10-02): documents user_listed, the version query, the listing reasons, the refresh response and the window of ten; the codex catalog bullet now says both sign-in kinds read their stored CLI list; read against services/model_catalogs.py (listing_key, user_listed_catalog), services/agents.py, services/jobs.py _listed_for_admission, routers/agents.py version, routers/settings.py models/refresh and user_cli_models.request_relisting. Earlier: Custom benchmarks, layer 1 API (2026-09-30): openapi.json regenerated with the custom benchmark, fork and private-version routes; the roster schemas and routes in it are unchanged. Earlier: Parity switches (2026-09-30): openapi.json gain the admin-only GET /health/capabilities (CapabilityReportRead, DeploymentCapabilityRead); read this note for any health or capability-report claim and found none; nothing changed. Earlier: OpenRouter drift threshold (2026-09-30, parity lane B review finding): the paragraph now says a refresh dropping more than max(5, a tenth) of eligible rows fails closed and the stale fallback serves the last good catalog; read against _DROP_FLOOR/_DROP_SHARE in _normalize and _fallback. Earlier: OpenRouter row tolerance (2026-09-30, parity lane B): added the paragraph 'One bad row costs that row, never the catalog' under ticket 169, read against _normalize, _catalog_model, _rate and prepare_run's unavailable-model refusal in direct_openrouter_gateway.py and the recorded 2026-09-30 live-body fixture. Earlier: Run-group cancel drains (2026-09-30): mapped through a touched web file; the note has no run-group or cancel claim; nothing changed. Earlier: Self-hosted alias quant (2026-09-30): self-hosted example aliases now name the build (unsloth ... -ud-iq1-m, digest only on collision) and the catalog model carries Studio's stated efforts with a null default; read against self_hosted.py gateway_alias, endpoints.py endpoint_catalog and agents.py _catalog_model; openapi.json diff read (RunRead model_quantization/model_reasoning, EndpointModelRead reasoning_efforts/default_reasoning_effort), no /agents contract change. Earlier: Roster verdict split (2026-09-30): Lazy Picker Reads gains the two-type client read (fetchAgentVerdicts / fetchAgentModels), row-by-row list parsing with unreadable rows, and the removal of the client's OpenRouter metadata rule, citing the server test that serves full OpenRouter rows without it; re-read against client.ts, contracts/index.ts, agents.py _deferred_catalog and _live_catalog. Earlier: CLI subscription models (2026-09-30): codex paragraph rewritten: a subscription choice lists its CLI models; borrowed_catalog named, including the judge picker (routers/judges.py); read against services/model_catalogs.py borrowed_catalog, agents.py _native_catalog_for, jobs.py admission and ports/model_gateway.py MODEL_LIST_REFRESH_SECONDS; test_a_codex_subscription_choice_lists_its_cli_models_not_the_api_keys and test_a_codex_subscription_launch_is_admitted_by_its_own_cli_models red then green. Earlier: Lazy picker reads (2026-09-29): GET /agents gains defer_models (verdicts only, models_deferred on the page) and agent=<name> (one full row, 404 when unknown); read the new section against routers/agents.py list_agents and services/agents.py list_agent_roster (_unread_catalogs, _deferred_catalog, the preferred row reusing its choice catalog), and the Contract Overview, Shared Model Lists and Credential Choices sections against the same code, unchanged. test_agents_deferred_models.py fails before and passes after; roster/payload/endpoint/judge suites green; openapi.json regenerated. Earlier: Exact-run stage (2026-09-28): JobSubmissionRead gains stage from sandbox_stage (GET /jobs/{job_id}); web job, runs and run-group wires share one sandboxStageSchema in runs-client.ts. Read the openapi.json diff against this note: the new field is on the job read, not the /agents roster. Attestation only, no body change. Earlier: judge catalog fix: fallback sentence updated for any-reason sibling failures. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 3b (2026-09-24): openapi.json gained two nullable TrialRead fields for the harness version check; the /agents roster contract documented here is unchanged. Earlier: harness versions layer 2 (2026-09-23): AgentRosterRead gains harness_versions (HarnessVersionsRead: versions, newest_version, synced_at), filled only when GE_HARNESS_VERSIONS_ENABLED is on and the harness has a release row. Read against services/agents.py and routers/agents.py. Earlier: ticket 442 (2026-09-23): openapi.json gained default_max_concurrency on UserCredentialRead (GET /settings/credentials), not on the roster; re-read the Credential Choices section against services/agents.py -- unaffected. Earlier: ticket 460 lane: GET /agents adds a byo_api_key route for every runnable key of any LITELLM_BYOK provider (list_agent_roster in services/agents.py), so a DeepSeek key lists deepseek/deepseek-flash and deepseek/deepseek-v4-pro; the sentence saying no DeepSeek BYOK route exists was removed. Read against services/agents.py. Earlier: ticket 460: added a `deepseek` PlatformGatewayProvider row; GET /agents' existing generic probe over PLATFORM_GATEWAY_PROVIDERS (routers/agents.py) now also calls litellm_proxy.platform_models for it, no code change to this route. No new field, no new route -- confirmed by test_agents_roster.py::test_agents_endpoint_surfaces_registered_platform_provider_models, updated to expect [\"cheaperinference\", \"deepseek\"]. No deepseek BYOK route yet (credential_provider enum migration not written). services/api roster/credentials/jobs/judges/run-groups suites and full test_migrations.py green, ruff and mypy clean, openapi.json regenerated. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: AgentCredentialChoiceRead gained default_max_concurrency, populated from the new subscription_max_concurrency_default(provider, kind) helper on the credential model rather than a per-CLI map, so the launcher's cap control defaults from the roster row and needs no new code for the next subscription provider; ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; then as before: endpoint re-probe on read (head 4588edea, 2026-09-16T21:09:17Z): the roster route (and judges) re-probes the caller's stale public endpoints before building the self-hosted catalog, using the caller's own stored token, once per 30-minute window with a 2-minute per-process backoff after a failure; no admission, routing, or trust boundary changed (the probe path is the existing manual refresh); API endpoint/self-hosted/roster/judge suites 149 green; then as before: PR 412 r1: AgentCatalogModelRead.provider (nullable, additive) joins every gateway catalog row so the picker names OpenRouter vs CheaperInference from data, never from the Harbor adapter prefix; openapi.json regenerated; roster suite 70 green; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: self_hosted_smoke_proven bullet updated for inherited platform proofs (PR 398 review); then as before: PR 391 r3: operator key is not codex platform coverage, rejected sibling key re-enumerates with the launching credential, reaper drains pipes itself; then as before; then as before: PR 391 r2: own-key-only enumeration, rejected key stays unavailable, bounded drain-then-reap for both CLI readers; then as before: PR 391 r1: codex-* API models admitted; codex CLI reader reaps on cancellation; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: launch-options layer 3 (restacked on PR 387 r1): web reads launch_options into launchOptions; then as before: PR 387 r1: launch option discovery skips degraded definitions and swallows loader failures; then as before: launch-options layer 2: launch_options per roster item from Harbor declarations; roster suite green; then as before: PR 384 r2: accepts_model_effort from the provider row's effort kwarg; roster suites green; then as before: PR 379 r7: workbench and launch request honour credential choices; web 928 green; then as before: PR 379 r6: credential_choices described as the offered subset; then as before: PR 379 r5: offered-only picker and OpenRouter choice rule; roster suites 70 green; then as before: PR 379 r4: credential_choice_overflow cap documented; roster suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: PR348 late-review re-attestation: transient BYOK cache-price registration does not change the agent roster JSON contract. Focused core/API checks passed. Earlier (main): Invite friends (2026-09-25): read against services/agents.py; the extended test_agents_roster case fails before and passes after. Earlier: Invite friends (2026-09-25): read against services/agents.py list_agent_roster and openapi.json; test_agents_roster green. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions layer 3b (2026-09-24): openapi.json gained two nullable TrialRead fields for the harness version check; the /agents roster contract documented here is unchanged. Earlier: harness versions layer 2 (2026-09-23): AgentRosterRead gains harness_versions (HarnessVersionsRead: versions, newest_version, synced_at), filled only when GE_HARNESS_VERSIONS_ENABLED is on and the harness has a release row. Read against services/agents.py and routers/agents.py. Earlier: ticket 442 (2026-09-23): openapi.json gained default_max_concurrency on UserCredentialRead (GET /settings/credentials), not on the roster; re-read the Credential Choices section against services/agents.py -- unaffected. Earlier: ticket 460 lane: GET /agents adds a byo_api_key route for every runnable key of any LITELLM_BYOK provider (list_agent_roster in services/agents.py), so a DeepSeek key lists deepseek/deepseek-flash and deepseek/deepseek-v4-pro; the sentence saying no DeepSeek BYOK route exists was removed. Read against services/agents.py. Earlier: ticket 460: added a `deepseek` PlatformGatewayProvider row; GET /agents' existing generic probe over PLATFORM_GATEWAY_PROVIDERS (routers/agents.py) now also calls litellm_proxy.platform_models for it, no code change to this route. No new field, no new route -- confirmed by test_agents_roster.py::test_agents_endpoint_surfaces_registered_platform_provider_models, updated to expect [\"cheaperinference\", \"deepseek\"]. No deepseek BYOK route yet (credential_provider enum migration not written). services/api roster/credentials/jobs/judges/run-groups suites and full test_migrations.py green, ruff and mypy clean, openapi.json regenerated. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 429: AgentCredentialChoiceRead gained default_max_concurrency, populated from the new subscription_max_concurrency_default(provider, kind) helper on the credential model rather than a per-CLI map, so the launcher's cap control defaults from the roster row and needs no new code for the next subscription provider; ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; then as before: endpoint re-probe on read (head 4588edea, 2026-09-16T21:09:17Z): the roster route (and judges) re-probes the caller's stale public endpoints before building the self-hosted catalog, using the caller's own stored token, once per 30-minute window with a 2-minute per-process backoff after a failure; no admission, routing, or trust boundary changed (the probe path is the existing manual refresh); API endpoint/self-hosted/roster/judge suites 149 green; then as before: PR 412 r1: AgentCatalogModelRead.provider (nullable, additive) joins every gateway catalog row so the picker names OpenRouter vs CheaperInference from data, never from the Harbor adapter prefix; openapi.json regenerated; roster suite 70 green; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: self_hosted_smoke_proven bullet updated for inherited platform proofs (PR 398 review); then as before: PR 391 r3: operator key is not codex platform coverage, rejected sibling key re-enumerates with the launching credential, reaper drains pipes itself; then as before; then as before: PR 391 r2: own-key-only enumeration, rejected key stays unavailable, bounded drain-then-reap for both CLI readers; then as before: PR 391 r1: codex-* API models admitted; codex CLI reader reaps on cancellation; then as before: codex catalog from the OpenAI API: CodexModelsCatalog composite + codex row enumerating kind; core and roster suites green; then as before: launch-options layer 3 (restacked on PR 387 r1): web reads launch_options into launchOptions; then as before: PR 387 r1: launch option discovery skips degraded definitions and swallows loader failures; then as before: launch-options layer 2: launch_options per roster item from Harbor declarations; roster suite green; then as before: PR 384 r2: accepts_model_effort from the provider row's effort kwarg; roster suites green; then as before: PR 379 r7: workbench and launch request honour credential choices; web 928 green; then as before: PR 379 r6: credential_choices described as the offered subset; then as before: PR 379 r5: offered-only picker and OpenRouter choice rule; roster suites 70 green; then as before: PR 379 r4: credential_choice_overflow cap documented; roster suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: PR348 late-review re-attestation: transient BYOK cache-price registration does not change the agent roster JSON contract. Focused core/API checks passed."
  status: pass
stale_after: "2027-08-31"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/self-hosted-model-relay.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
---

# Schema: Agent Roster and Harness Interface Contract

## Contract Overview

`GET /agents` resolves every native Harbor 0.22 harness and twelve maintained
direct policies against the caller's credential metadata and the retained
harness registry. It returns availability, an actionable refusal reason, a
model catalog, and source-backed routing facts. The default page size is 100,
which includes all 53 current roster rows; explicit `limit` and `offset` remain
bounded pagination controls.

Direct policies use the OpenRouter API-key credential path. Their binding,
source identity, retained gateway proof and declared provider/routing facts all
have to agree before the roster admits a route. `GET /agents/catalog` combines
pinned native discovery with all 26 maintained provenance entries and preserves
a failed direct import as a blocked item instead of hiding it. The GUI does not
yet provide select-to-results acceptance for these policies.

The shared vocabulary in `ge_core.models.agent_roster` includes:

- `AgentAvailability`: `available` or `unavailable`.
- `ModelCatalogState`: `runtime_default`, `credential_derived`,
  `gateway_proven`, or `unknown`.
- `HarnessRoutingClass`: shared, adapter, subscription, credentialless, or
  unproven routing.
- `HarnessRoutingMechanism`: direct LiteLLM, resolved model connection, agent
  environment, external CLI, credentialless, or undetermined.
- `NativeAgentDefinition`: the provider, credential kinds, catalog state, and
  optional pinned-Harbor model connection for one discovered harness.

The API schema adds caller-specific credential identifiers, bounded live model
metadata, and retained proof fields. A `gateway_proven` row's `model_catalog`
and `gateway_models` merge the platform's public live OpenRouter catalog with
provider-tagged operator registrations read from LiteLLM's control-plane
`/model/info`. CheaperInference rows keep ids such as
`cheaperinference/gpt-4.1-nano`; the prefix is part of route identity. **460:**
`GET /agents` probes every non-OpenRouter `PLATFORM_GATEWAY_PROVIDERS` row
generically (`routers/agents.py`); adding the `deepseek` row was the entire
roster-side change -- once synced, `deepseek/<model>` rows appear in
`model_catalog`/`gateway_models` the same way CheaperInference's do, with no
schema or route change. Only when
neither source returns usable models does the row fall back to its one retained
gateway-smoke model;
operator registrations are sorted by qualified provider model id, take
precedence over duplicate OpenRouter ids, and share the roster page limit.
Malformed or incomplete LiteLLM price metadata is omitted without dropping an
otherwise valid registered model.
missing gateway lifecycle configuration, stale evidence, or a moved source
proof keeps the harness unavailable outright.

`model_routes` is additive to the legacy singular catalog fields. Each route
names its funding route and LiteLLM delivery, and a BYOK route also carries the
provider, caller-owned credential UUID, and nullable credential label. Clients
must retain that label when mapping the strict wire schema so users can identify
the funding credential at selection time. Equal canonical models on
Platform and BYOK routes remain separate choices; clients must preserve the
route tuple instead of deduplicating by model string alone.

Every runnable API key of a `LITELLM_BYOK` provider (CheaperInference, and
DeepSeek since 460) adds one `byo_api_key` route to each gateway-proven harness,
its `provider` the key's own and its `choices` the key's live catalog, e.g.
`deepseek/deepseek-flash`. These routes are absent while the server kill switch is off.
When present they carry compact canonical `choices`; the API intentionally omits
the repeated full `models` metadata from each harness row. Price authority stays
in the server-side admission catalog.

## Shared Model Lists (PR 236)

The list envelope is `AgentRosterPage`: a `Page[AgentRosterRead]` plus
`shared_models`, a table keyed by content hash. After paging, every catalog
whose `models` list appears more than once on the page (`model_catalog`,
`gateway_models`, `self_hosted_models`, each `model_routes[].catalog`) carries
`models_ref` and an empty `models`; the full rows live once in
`shared_models[models_ref]`. `choices` stay inline so selection never depends
on the table, and a page with no repeats omits `shared_models`. The web client
hydrates references in `fetchAgentModels` (the one-row full read) and refuses a
dangling one; the verdict list reads no catalogs, so it ignores the table. Measured
on the dev roster: 18.2 MB became 0.37 MB for 53 agents.

## Lazy Picker Reads (2026-09-29)

The launcher no longer waits for every model list before it lists harnesses.
It reads the roster twice, both through `GET /agents` and one assembly
(`list_agent_roster` in `services/agents.py`):

- `defer_models=true` returns every row's final `state`, `reason`, credential
  identity and `credential_choices`, with every model list empty:
  `model_catalog.choices` and each choice's catalog are empty, `gateway_models`
  and `self_hosted_models` are null, `model_routes` is empty and
  `harness_versions` is null. The page carries `models_deferred: true`; a plain
  read omits the field. This read fetches only the OpenRouter catalog, because
  OpenRouter-path verdicts depend on it. It skips every stored CLI list, the
  per-credential account catalogs, the BYOK catalogs and the platform gateway
  probe. The stale-endpoint re-probe still runs: a public self-hosted endpoint
  counts as live only while its probe is under 30 minutes old, and that
  liveness decides some rows' `state`.
- `agent=<name>` returns a one-row page for that agent, identical to its row
  in the full roster. It skips other agents' CLI catalogs (provider rows whose
  `harness` names another agent). An unknown name is a 404. With `version=`, a
  stored CLI list reads at the picked release instead of the newest; a `version`
  without `agent`, or a release the harness release catalog never held, is a 422.
  Other agents ignore it.

The web client (`usePickerRoster` in `web/src/data/hooks.ts`) renders the
deferred list and fetches `agent=<name>` on every pick, with no client-side
reuse. The selector adds the target only once that row arrives, so a default
model always comes from a full row. The selector enables deferred options that
depend on model data and runs those checks when the option is picked.

**Stored CLI lists (2026-10-02).** For `codex`, `claude-code` and `agy`,
`model_catalog` and each choice's catalog are the picked sign-in's list as the main
VM stored it, marked `user_listed: true` (omitted otherwise). A release with no
good list of its own reads the sign-in's newest list, and the catalog's `endpoint` names
the release it was listed at, and the catalog carries it as `listed_release`
(omitted for claude-code's one unversioned list). With no list at all, or a failed list being listed
again, the catalog is unavailable with reason `listing`; a listing whose attempts
all expired reads `listing_timed_out`. `POST /settings/credentials/{id}/models/refresh`
returns `{requested: [{harness, version}]}`, one listing per CLI it queued.

From 2026-09-30 the web client reads the two responses as two types. The
deferred page's model keys are placeholders shaped like a real empty catalog,
so `fetchAgentVerdicts` parses each row as an `AgentVerdict`, which has no
model fields; `fetchAgentModels` parses the one-row read as an
`AgentRosterEntry`, which adds them. Every model reader takes the full type, so
`tsc` refuses a verdict handed to one. The list is parsed row by row: a row
this bundle cannot read (a newer API's enum value, say) comes back in
`unreadable` and shows as one disabled option instead of failing the list. The
client no longer asserts that an OpenRouter row carries live catalog
metadata, because full OpenRouter rows legitimately omit it (two keys and no
default: `model_catalog` stays the bare default, pinned by
`test_several_openrouter_keys_without_a_default_offer_a_choice`). A catalog
that carries `models` is written only by `_live_catalog` in
`services/agents.py`, which always sets its freshness and timestamps. The
web tests serve two recorded rows (`web/src/data/__fixtures__/`): `junie` as
`GET /agents?defer_models=true` returned it on 2026-09-30, and `aider` dumped
from that server test with `model_dump(mode="json", exclude_unset=True)`, its
synthetic credential ids swapped for uuid4s as production issues. Measured locally against
Cloud SQL: the deferred list takes 0.27–0.35 s warm and weighs 64 KB, against
1.1 s and 467 KB for the full roster. A codex pick takes 5.1 s cold (the CLI
run) and 0.61 s warm.

## Credential Choices (2026-09-14)

When several usable vault credentials fit an agent and none is the designated
default, the roster no longer hides the native path. Each item carries:

- `credential_choices`: the offered runnable credentials for the agent's
  provider and kinds, at most `MAX_CREDENTIAL_CHOICES` (the rest are counted in
  `credential_choice_overflow`, never enumerated) — `credential_id`, `kind`,
  `source`, `label`, `preferred`, and the
  `model_catalog` that credential path derives (the provider's live row outranks
  the credential-path settings list). Lists repeated across items compact through
  `shared_models` like every other catalog.
- `credential_choice_required`: true when no choice is preferred. The agent is
  `available`, `satisfying_credential_id` is null, the agent-level `model_catalog`
  stays empty (nothing is selected for the caller), and the launcher refuses to
  submit a native target until one choice is on it.

- `credential_choice_overflow`: runnable credentials beyond the per-agent cap
  (`MAX_CREDENTIAL_CHOICES`, 8). Choices are offered preferred-first, then by
  most recent use, then newest; the remainder is counted, not enumerated, so one
  caller cannot inflate provider I/O or the response (Codex security, PR 379).
  The launcher shows the count and points at Settings to mark a default, and
  lists only offered credentials as selectable (an unlisted one has no scoped
  catalog yet).
- OpenRouter agents follow the same rule: several usable keys and no default
  leave the agent `available` with `credential_choice_required`, each choice
  carrying the public OpenRouter catalog filtered through the pinned Harbor
  route, instead of the former "revoke extras" refusal.

- Every launch surface honours the pick: the run launcher's route picker, the
  task and draft workbench (model discovery lists choice catalogs and offers a
  credential select), and the launch request itself reads the Harbor model name
  from the picked choice's catalog rather than the empty agent-level one.

- `launch_options` (2026-09-14, launch-options layer 2): the pinned Harbor
  agent's user-facing tunables, read from its own `CLI_FLAGS` / `ENV_VARS`
  declarations and filtered by `LAUNCH_OPTION_POLICY`, each as `{name, kind
  (str|int|bool|enum), choices, default, source, catalog_field}`. A row with
  `catalog_field: "efforts"` takes its choices from the picked catalog model's
  `efforts` (codex `reasoning_effort`); every other row carries Harbor's
  declared choices (claude-code `reasoning_effort` incl. `ultracode`,
  `max_turns`). Denied names (`test_cmd`, `permission_mode`, cost limits, ...)
  never appear; a harness Harbor never pinned lists none. The web maps the
  list to `AgentRosterEntry.launchOptions` and renders one control per row.
- `accepts_model_effort` (2026-09-14): true when the agent's provider row names
  a Harbor reasoning-effort kwarg (`effort_agent_kwarg`, codex today), which is
  the same as a `launch_options` row bound to `efforts`. It is the alias flag
  for the `model_effort` request field; the web no longer reads it (layer 3)
  and both leave the API after one release.

- codex model catalog (2026-09-14, codex-catalog-from-openai-api; stored since
  2026-10-02): each codex choice, subscription or API key, lists what codex itself
  lists for that sign-in (`codex debug models`, `list` visibility, with its
  `efforts` and `default_effort`), stored by the main VM. A subscription's list is
  its account's live catalog; an API key's is the release's bundled one. A sign-in's
  own list never borrows another credential's, in the roster choice, at admission
  and in the judge picker (`/judges/models?credential_id=`).

`satisfying_credential_id` keeps its meaning: the preferred or sole runnable
credential, and the `preferred` flag marks the same one inside the choices.

## Example Gateway-Proven Item

```json
{
  "name": "goose",
  "state": "available",
  "credential_provider": null,
  "credential_kinds": [],
  "satisfying_credential_id": null,
  "satisfying_credential_source": null,
  "reason": null,
  "model_catalog": {
    "state": "gateway_proven",
    "choices": ["inclusionai/ling-3.0-flash-fin:free"]
  },
  "routing": {
    "classification": "shared-routing",
    "routing_mechanism": "resolved_model_connection",
    "accepted_providers": ["anthropic", "openai"],
    "model_name_separator": "/",
    "credential_channel": "model_connection",
    "source_sha256": "retained-source-sha256",
    "gateway_smoke_proven": true,
    "gateway_smoke_model": "openrouter/inclusionai/ling-3.0-flash-fin:free",
    "evidence_freshness": "fresh",
    "evidence_error": null
  }
}
```

## Self-Hosted Fields (ticket 144)

`routing` gains two facts and the item gains one optional catalog:

```json
{
  "routing": {
    "self_hosted_smoke_proven": true,
    "self_hosted_smoke_model": "sh-1a2b3c4d-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m"
  },
  "self_hosted_models": {
    "state": "gateway_proven",
    "choices": ["sh-1a2b3c4d-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m", "sh-1a2b3c4d-gemma-4-2b"],
    "freshness": "fresh",
    "models": [
      {
        "provider_model_id": "sh-1a2b3c4d-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m",
        "harbor_model_name": "openai/sh-1a2b3c4d-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m",
        "display_name": "Qwen3.8-Flash-Next-GGUF · UD-IQ1_M · workstation",
        "context_length": 8192,
        "supported_parameters": ["tools", "reasoning"],
        "efforts": ["low", "medium", "high", "xhigh"],
        "default_effort": null,
        "price": null,
        "is_free": true,
        "available": true
      }
    ]
  }
}
```

- `self_hosted_smoke_proven` is set by a retained proof whose `provider` is
  `self-hosted`, or (since 2026-09-15, principal ruling) by a retained
  platform-gateway proof at the current pin, source hash and protocol: same
  gateway, same wire protocol, no second canary. `self_hosted_smoke_model` is
  the alias of a retained self-hosted proof only; it is absent when the flag
  was inherited, so it is evidence of a self-hosted run, not a restriction.
- `self_hosted_models` is present only when the harness is proven *and* the
  caller has a connected server with models; its `choices` are the aliases
  the run surface may submit as `provider_model_id` with `gateway: "litellm"`.
  It is caller-private: another user's roster never lists these aliases.
  Since 2026-09-30 an alias names the build (`…-ud-iq1-m`) and carries a
  digest only on collision; `efforts` are the tiers the server stated (Studio's
  loaded `/v1/status`), with no default when the server states none. No
  launcher control binds them: a self-hosted pick is a gateway route, which
  offers no launch options.
- `/judges/models` lists the `self-hosted` source with only certified
  aliases, `credential_required: false`, and `judge_route_prefix: "openai"`.

## OpenRouter Catalog Completeness and Search (ticket 169)

The direct OpenRouter gateway (`packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py`)
used to sort the eligible provider catalog alphabetically and return only
`models[:512]`, silently dropping every model past that cutoff while still
reporting `provider_total` and `truncated`. It now retains every eligible row
up to a documented safety ceiling (`_CATALOG_SAFETY_CEILING`, 8192 as of 2026 --
well above OpenRouter's real catalog size). `model_catalog.truncated` at the
*adapter* is therefore always `false`: a ceiling breach fails the whole
catalog closed (`invalid_response`) rather than serving a silently partial
one.

**One bad row costs that row, never the catalog (2026-09-30).** `_normalize`
validates the envelope whole and each eligible row alone (`_catalog_model`). A
row whose schema fails, or whose price `_rate` or `ModelPrice` refuses, is
dropped, and one warning per refresh counts the drops and names up to ten ids.
That covers OpenRouter's `-1` router prices: `openrouter/*` routers were
always excluded by id before pricing, but `typesafe/jev-router` sits under a
publisher namespace, and on 2026-09-30 its `-1` blanked the catalog in dev and
prod (`invalid_response`). The catalog still fails closed for a body defect:
bad JSON, a duplicate key, structural bounds, oversize, the row ceiling, a
`data` that is not a list of objects, a duplicate id (dropped rows included),
or broad drift: more rows dropped than five or a tenth of the eligible rows,
whichever is larger, fails closed so the last good catalog keeps serving stale
instead of a tiny fresh one replacing it. A dropped row is absent from the snapshot,
so `prepare_run` refuses it as unavailable, and an unpriced route never
reaches the spend check. `pricing.overrides` is still not read.

**The roster response bounds what it embeds per row, independently of the
adapter (PR 236 review).** `list_agent_roster` (`services/api/src/ge_api/services/agents.py`)
retains the adapter's full snapshot for search and admission, but caps each
compatible harness row's embedded `model_catalog`/`gateway_models` page to
`_ROSTER_CATALOG_PAGE_SIZE` (200) entries -- copying the whole low-thousands
catalog into every row on `GET /agents` bloated the response before search was
even usable. `provider_total` on the roster's per-row catalog is the harness's
true compatible count (not the raw provider total), and `truncated` is `true`
once that count exceeds the page. A model past the page is never lost: it is
reachable via `GET /agents/openrouter/models`, and launch admission
(`prepare_run`) never reads the roster's embedded page at all -- it checks
Harbor-routing compatibility against a freshly fetched catalog, so a page
boundary can never make a real model unlaunchable.

`GET /agents/openrouter/models` is the server-owned search and pagination
surface over that same full snapshot -- for a picker that should not need to
load the whole catalog before the caller searches it. Query parameters:

- `q` (optional): case-insensitive substring match over `provider_model_id`
  and `display_name`; exact matches rank first, then prefix, then substring,
  alphabetical within a tier.
- `free_only` (optional, default `false`): keeps only models whose
  authoritative price fields are all zero.
- `limit` / `offset`: standard pagination, `limit` clamped server-side.

Response shape:

```json
{
  "items": [ /* AgentCatalogModelRead, the same per-model shape as model_catalog.models */ ],
  "total": 42,
  "limit": 20,
  "offset": 0,
  "provider_total": 611,
  "freshness": "fresh",
  "reason": null,
  "observed_at": "2026-09-05T18:00:00Z",
  "fresh_until": "2026-09-05T18:05:00Z",
  "stale_until": "2026-09-05T18:30:00Z"
}
```

`total` is the match count after `q`/`free_only`; `provider_total` is the
whole retained catalog regardless of filter, so a client can render "showing
X of Y matches (Z total models)". The endpoint is credential-scoped and
revocation-checked identically to `GET /agents` (a revoked credential mid-
request invalidates the result); it never authorizes a run by itself -- launch
admission still re-validates the exact selected model against a fresh
snapshot in `prepare_run`.

## Persisted result identity is not roster identity

Benchmark result rows now display provider, model, harness, and reasoning effort
from each run's persisted evaluation configuration. The task-run batch contract
also returns persisted judge selectors and credential-source categories, but
the benchmark task table does not render them. The contract does not add fields
to `GET /agents` or use the mutable roster to fill missing historical result
identity; unresolved evidence remains explicitly unresolved.

## Harness versions (2026-09-23)

`AgentRosterRead.harness_versions` lists the releases a harness card may pick: `versions` is the newest `GE_HARNESS_VERSION_WINDOW` (default 10 since 2026-10-01) live releases, newest first; `newest_version` is the release a launch with no pick freezes; `synced_at` is the last successful catalog sync. It is `null` while `GE_HARNESS_VERSIONS_ENABLED` is off or when the harness's installer ignores a version, and an empty list with null fields for a pickable harness whose catalog is still empty.

## Platform routes are the owner's (2026-09-25)

`list_agent_roster(..., platform_funded_routes=False)` omits the `platform` model route and does not mark a harness gateway-proven through it. A harness left with no route reads "This harness runs only on the platform key, which is the owner's."

A non-owner outside `local` also gets `gateway_models: null`: the launcher offers that catalog before any `byo_api_key` route, so leaving it in would default the pick to the owner's key.

## OpenAPI export and custom benchmarks (2026-09-30)

`openapi.json` gains the custom benchmark, fork and private-version routes and
`custom_benchmark_id` on run groups. The agent roster's schemas and routes in the
export are unchanged.
