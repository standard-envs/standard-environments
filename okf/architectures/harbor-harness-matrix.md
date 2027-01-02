---
type: architecture
title: "Harbor Harness and Provider Matrix Architecture"
description: "Registry authority, credential channels, and retained proof for Harbor model routing."
resource: "packages/ge-core/src/ge_core/harbor/provider_support.py"
tags:
  - architecture
  - harbor
  - agent-harness
  - provider-matrix
  - model-routing
  - openrouter
  - cheaperinference
timestamp: "2026-12-14T02:19:48Z"
status: stable
sources:
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
verified:
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:52:41Z"
    details: "Attestation only (target reads, 2026-10-12): deps.py, which this note lists as a source, gains target_slot and a shared _hold_slot (upload_slot keeps its behaviour); nothing this note describes changed. Earlier: Attestation only (in-app plugins, 2026-10-11): no text changes; the settings router gains GET/PUT /settings/plugins beside the credential routes this note names. Earlier: Attestation only (repo sources, 2026-10-10): deps.py adds the GitHub App dependency (get_github_app, github_app_config); settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Attestation only (self-service keys, 2026-10-08): no note text changes; deps.py gains require_session and routers/settings.py the API key routes. Earlier: Email from the token (2026-10-08): the settings-router sentence drops POST /settings/profile/email-sync, which this branch removes. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): the model-search paragraph gained a sentence: a searched gateway pick past the embedded page launches on the gateway. No harness, provider or catalog claim changes. Earlier: User profiles (2026-10-07): the settings-router sentence now names the profile routes beside the spend limit; no harness, provider or catalog claim changes. Earlier: Compute credential (2026-10-07): attestation only. The diff's change to routers/settings.py makes GET /settings/credential-options also list compute providers (delivery `compute`); this note describes no credential-options behaviour, and the launch form's Credential / route dropdown it does describe gains no entry. Earlier: Compaction switch (2026-10-07): seven more rows, delivered through Harbor's agent_settings argument. Earlier: Compaction switch (2026-10-07): per-agent compaction settings, sent only as each agent's own setting and never as a context size. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; the launcher still renders a self-hosted target's fields from the model's sampling_fields, which now may include reasoning. Earlier: Attestation only (sampling save button, 2026-10-06): one warning's wording; no claim in this note moves. Earlier: Attestation only (round completion spend limit, 2026-10-06): one function renamed, behaviour unchanged. Earlier: Self-hosted sampling (2026-10-04): the launch-options passage names the sampling kwargs group the runner splits off, and that the launcher's sampling fields come from the model. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form."
    method: "Searched the note for upload_slot, UploadSlot, target_slot, target read, upload session, /targets and deps.py; the hits are the source list and unrelated uses of signed. The rest of the note was not re-read. Earlier: Searched for /settings routes and the harness registry; the credential and catalog routes it describes are unchanged. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Self-service keys (2026-10-08): searched this note for settings routes, deps and API keys; nothing it states rests on them. Earlier: Email from the token (2026-10-08): read that sentence against routers/settings.py after the route was removed; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): read that paragraph against agentOffersGatewayModel and agentUsesGatewayRoute in harness-routing.ts after the change. The rest of the note was not re-read. Earlier: User profiles (2026-10-07): read that sentence against routers/settings.py; deps.py gained only get_workos_users, which no harness route uses. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read the settings.py hunk, then this note's source-selection passage against services/agents.py, where an agent's candidates are filtered by `definition.credential_provider`; no harness names a compute provider. The rest of the note was not re-read. Earlier: Compaction switch (2026-10-07): re-read the compaction section against the sixteen registry rows and compaction.py after the pin move to 66d96fd4; the seven agent_settings rows are checked against the pinned Harbor adapters by test_every_agent_settings_row_names_an_adapter_that_takes_them; the rest of the body was not re-read. Earlier: Compaction switch (2026-10-07): read this note's compaction text against ge_core/harbor/compaction.py, the nine registry rows, jobs.py, local_runner.py, harbor_process.py and evaluation_config.py at this branch's head; the rest of the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the sentence on sampling_fields against agent-selector.tsx, where only a type widened; the body was not otherwise re-read. Earlier: Attestation only (sampling save button, 2026-10-06): harness-routing.ts changes the wording of the launch warning for an unsaved sampling edit; read this note's sentence on where the launcher's sampling fields come from (the model's sampling_fields): it does not quote the warning, so no claim moves. Earlier: Attestation only (round completion spend limit, 2026-10-06): services/agents.py makes _gateway_selection_id public as gateway_selection_id with the same body, so round completion can name a gateway target the way the roster does; read the sentence on OpenRouter's bare selection ids and the gateway_models paragraphs against the function: no claim moves. Earlier: Self-hosted sampling (2026-10-04): read against adapters/local_runner.py _render_config, harbor/sampling_kwargs.py, harbor/custom_agents.py run_sampling_fields and web components/agent-selector.tsx (the model-sampling launch step). Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Compared the legacy file's section outline with this note before deleting it; no legacy text was ported. Earlier: OKF sweep (2026-10-02): read the routing, direct-API catalog, self-hosted route and harness versions passages against harness-routing.ts, model_catalogs.py, provider_http_catalogs.py, model_providers.py, routers/settings.py, models/self_hosted.py, harness_registry.py and harness_releases.py. Earlier: agy review fixes (2026-10-02): launch_options_for marks a bound efforts option required from the row's effort_required, so only agy's base is held to a tier; read against launch_options.launch_options_for and model_providers (the agy row's effort_required). Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification."
    status: pass
  - by: "codex/harbor-analysis-review"
    at: "2026-10-12T14:47:12.730417+00:00"
    method: "Scoped check: read the self-hosted proof paragraphs against HarnessRegistryView.self_hosted_plan and names_self_hosted_model; analysis legacy-alias regression passes with self-hosted-only proof. Other harness rows and live proofs were not re-verified."
    status: pass
stale_after: "2027-03-07"
related:
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "packages/ge-core/src/ge_core/pinned_clis.py"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/architectures/muse-code-harness.md"
  - "okf/schemas/agent-roster.md"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "okf/research/acceptance-trials.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes: []
covers:
  - "services/api/src/ge_api/adapters/harbor_roster.py"
  - "web/src/lib/harness-routing.ts"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/pin.py"
  - "packages/ge-core/src/ge_core/models/agent_roster.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/services/agents.py"
  - "web/src/components/agent-dropdown.tsx"
  - "web/src/components/agent-selector.tsx"
  - "web/src/components/credential-switch.ts"
  - "web/src/components/harness-version-picker.tsx"
  - "web/src/components/openrouter-model-combobox.tsx"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/model_providers.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/model_shapes.py"
  - "packages/ge-core/src/ge_core/benchmark_agents/model.py"
  - "services/api/src/ge_api/deps.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/settings.py"
---

# Harbor Harness and Provider Matrix Architecture

## Direct benchmark policies (2026-09-10)

The [agent catalog](../agents/README.md) supplies twelve maintained direct
`BaseAgent` bindings. The factory-derived registry includes them in the runtime
roster and local runner, and the API serves them through `GET /agents`. Their
source identities cover the policy closure, declared routing symbol, gateway
channel and admission blocker. Admission rederives evidence that each policy
calls `scoped_model_kwargs`, while cold imports use the local LiteLLM cost map.
That function also applies `GE_PROMPT_CACHE_MODELS` when the runner set it from the
admitted route, so each of those ports, `archipelago_responses` included, sends the
admitted model's cache markers without a per-port decision. Their shared `Usage`
tally also counts each reply's serving provider into the trial's
`agent_result.metadata.served_by_calls` (2026-11-14, #1610; platform-gateway,
"Serving provider"), with no per-port code. `archipelago_singleshot` streams, so it
passes the assembled reply's provider metadata and reads the provider LiteLLM keeps on
the stream object, taken from a usage-only chunk (#1894, #2479).
`benchmark_agents/model.py` is a common
source path, so that edit changed every direct port's source hash. The retained
snapshot is rebuilt when its hashes no longer match this image
(`current_harness_registry`), and a smoke proof stays valid after an agent edit
(ruling 2026-09-30).
A policy's closure is its declared files plus the shared ones
(`_COMMON_SOURCE_PATHS`), and `test_direct_port_source_closure.py` fails when a
hashed file imports a `ge_core` module the closure leaves out, relative imports
included. Parent package `__init__.py` files stay unhashed: Python runs them
on every port import, but the modules they load only define names, and a port
that uses one of those names imports it from the package, which the test then
flags, the root `ge_core` package included. The key names a port shares with the runner and the recorder
(`SERVED_BY_CALLS_KEY`, `PROMPT_CACHE_MODELS_ENV`) live in
`benchmark_agents/port_keys.py`, a shared path, so renaming one changes every
port's hash; they used to sit in `trajectory_metrics.py` and
`provider_upstreams.py`, which no closure hashed. The check also found
`enterprisebench-react` running `apex_swe_model.py`'s context limit and history
count without hashing that file, and it was added to the policy's closure
(2026-11-16, #1983). Both changes moved the source hashes once.
`custom_agent_binding` and `load_custom_agent_class`, which find a binding and
import its class, moved from `harbor/custom_agents.py` to
`harbor/custom_agent_loader.py`, a shared path. `harbor/import_environment.py`,
which selects LiteLLM's local cost map for that import and (`launch_options._agent_class`
included, 2026-11-18) notes the import site and clears tracebacks on module-scoped import
errors so optional dependencies never pin caller frames, became a shared path too.
Neither the loader code nor `import_environment.py` was hashed before.
`custom_agents.py` now holds only binding data, which the hash covers field by
field. A hashed file may import only `CUSTOM_AGENT_BINDINGS`,
`CustomAgentBinding` and `ModelAPIOperation` from it; the closure test flags any
other name. This moved every direct port's source hash once (2026-11-16, #2024),
and the 2026-11-18 import-traceback note edit moved it once more.
Fourteen retained real-run records prove all twelve policies. Each records the
source hash it ran on, and proofs are matched on harness and protocol, not on
that hash, so they still hold after these source edits. The runner image contract covers the complete declared source
closure. Harbor still owns execution and environments; GUI select-to-results
acceptance remains a separate gate.

## Implemented contract (source checked 2026-09-05)

Harbor's installed factory, pinned revision, provider declarations, and retained
smoke ledger determine available routes. The registry in `harness_registry.py`
binds its snapshot to those inputs. A handwritten harness count or table copied
from an older Harbor release is not current admission authority.

Since SN-U13 (2026-10-01) the API keeps that snapshot as a row, not a file:
`harness_registry_snapshots` (migration `5d1f7b4c8e3a`) holds one row per
`harness_registry_source_key`, a digest of the schema version, Harbor source, custom
agent sources and the proof ledger the image ships, so two images in a rolling deploy
never overwrite each other's row and a row a day past use is dropped on the next save.
`deps.get_harness_registry` reads the row on every request through `admitted_registry`
(`services/harness_registry_rows.py`), which the worker's stored agent verdicts read too
(STA-224); there is no per-process view, 60-second TTL or reset call any more. An `asyncio.Lock` keeps one rebuild
(`build_harness_registry`, off the event loop) per process, and readers during a
rebuild get the stored rows, which cannot route once expired. A failed first build
stores its error and a failed refresh stores the snapshot marked stale; either waits
`HARNESS_REGISTRY_RETRY_SECONDS` (30 s) before any replica tries again. The lock is per
process, so a failed build's save (`save_failure`) writes only while the row still holds
what that process loaded, or when no row exists. A good row another replica saved during
the failed build stands, and the failed process serves it (STA-383). An unreadable
Harbor pin leaves no key to store a row under, so it answers an unavailable view and
nothing is saved. The API reads proofs only from
the seed ledger shipped in its image. The operator CLI (`se registry
refresh-harnesses`, `smoke-gateway`) is offered only where `ge_cloud_run_identity` is
installed, today wherever `ge-core` is (ADR-0030). It keeps its local `harnesses.json` and
`gateway-smokes.json` and shares `build_harness_registry`, `stale_harness_registry` and
`current_harness_registry` with the API. `gateway_smoke_proof_from_trial_result`
accepts a trial only with `exception_info: null` and a valid verifier `reward == 1.0`,
and `se registry smoke-gateway` additionally requires positive token usage from
`agent_result` or a single LiteLLM `key_usage` read before revoking the scoped key.

The registry distinguishes a source-supported route from retained runtime proof
and from an explicit blocker. Credential delivery channels and wire protocols
are separate facts: OpenAI-compatible, Anthropic-compatible, and Responses
transport cannot be inferred from a harness's native subscription login.
The API roster and agent selector consume the registry contract.
From 2026-09-29 the selector lists a deferred roster. The checks that read
another agent's model lists ("different routing path", "does not offer") run
once a pick's full row arrives, and a refusal shows as an alert. From
2026-09-30 the options are verdicts and the cards read picked agents' full rows
only; a card whose row is loading or failed says so, and a list row the bundle
cannot read is a disabled option naming the parse error.
The API `agents.py` service combines credential health, provider compatibility,
retained gateway proof, and model availability into each caller's roster.
The Harbor roster adapter derives native definitions and credential/provider
compatibility from the pinned runtime. The frontend `harness-routing.ts` helper
uses the served roster and catalog freshness to determine offered models and
native, platform-gateway, or self-hosted route selection. Since 488 it does not
refuse a target whose credential row simply cannot list, since
`credential_models_catalog` answers `listing_unsupported` for it, and it matches a
listed model by provider id or Harbor name (a native target stores the provider's own id).
A stored account list, including OpenRouter's own-key list, stays selectable at
its recorded price age; only live listings have a picker-side price deadline.
Submission independently checks a fresh own-key price.
When the vault holds more than one usable credential for the agent's provider
and kinds, the launch form's route select lists each one (the same
`GET /settings/credentials` rows the judge picker reads) and the chosen `credential_id`
travels on the launch; with no list it falls back to the server's preferred
credential (PR 346).

**Hosted team credentials.** [ADR-0082](../adrs/adr-0082-team-credentials.md)
lists the routes a hosted team's seat may take. They are the ones an ordinary run takes.
`resolve_team_seat` and `resolve_team_judge` check role-specific selections
against the supplied catalogs. Compatibility alone grants no launch access.
`team_cli_route` derives the route from this registry and the key's provider and kind, and a hosted launch
freezes the result ([run submission](run-submission.md#seat-and-judge-credentials-2026-12-22-sta-1073)).

**460:** DeepSeek is the second `LITELLM_BYOK` row (`ModelProvider` in
`model_providers.py`). A stored DeepSeek key adds a `byo_api_key` route exactly
as CheaperInference's does, under the same `GE_CHEAPERINFERENCE_BYOK_ENABLED`
switch, with the same OpenAI-compatible Harbor channel and no new credential
channel. Its models are `deepseek/<model>`. The provider registry also
accepts `openai/byok/deepseek/<model>` for a keyed judge.
Its static prices include DeepSeek's peak cache-hit
rate (`ProviderPrice.input_cache_read_usd_per_million`, re-read 2026-12-23),
which reaches both the catalog route price and the gateway registration.

**CLI API proxy (STA-852).** The pinned Antigravity adapter accepts
`AGY_LLM_GATEWAY_URL`, `AGY_LLM_GATEWAY_API_KEY` and the OpenAI wire protocol.
The adapter uses those settings for the proxy endpoint and client key.
The picker uses the harness's registered provider for native CLI proxies.
Antigravity can list both Gemini and Claude IDs. Claude Code lists the
Anthropic proxy. Generic clients retain explicit proxy choices, and a provider
without a dedicated CLI remains available to clients using its protocol. A team
seat also offers the other providers' proxies that a launch admits by name
(`named_proxies`), so Claude Code can run on a DeepSeek proxy there. No
LiteLLM route or gateway smoke proof is involved. Proxy routes offer reasoning
effort when the harness accepts it and the saved model lists compatible levels.
Harbor checks and trial rendering apply the pinned CLI transport settings
after user option admission. Grok and Pi require their chat protocol options.

**Own-key upstreams (2026-10-22):** a stored Anthropic, OpenAI or OpenRouter API key
adds a `byo_api_key` route the same way, from its `PROVIDER_UPSTREAMS` row, to every
gateway-proven harness except one that takes that provider's key itself (claude-code
for Anthropic, codex and qwen-coder for OpenAI, the archipelago family for OpenRouter);
those keep their native route. `GateKind.EXPLICIT_OPENAI_HANDOFF` rows now also record
every provider a `provider in {...}` test in the agent's source names, so opencode's
row accepts `anthropic`, `google` and `openai` rather than OpenAI alone; no other
handoff row's source has such a test.

CheaperInference adds a credential-bound `byo_api_key` route without adding a
new Harbor credential channel. The API advertises the provider only while the
rollout switch is enabled. With the switch off, it refuses both a new key and a
secret replaced through `PATCH /settings/credentials/{id}`. It validates its
catalog with the selected vault key and returns route catalogs keyed by
credential identity and secret reference, so a replaced key is listed again
from scratch. The selector preserves
that identity from model discovery through every compatible harness; Harbor
receives only the job-scoped LiteLLM key.

For new agent and judge choices, `ModelCatalog.__post_init__` in
`ge_core/ports/model_gateway.py` removes exact provider IDs listed in
`RETIRED_MODELS` in `ge_cli_core/models/model_providers.py` and subtracts
the removed entries from `provider_total`. This covers direct Anthropic
listings, saved host CLI lists and CLI API proxy snapshots. Other providers
and past trials retain their model names.

The API `model_catalogs.py` service supplies both agent and judge catalogs. It
selects runnable credentials by provider. The six CLI rows (`codex`,
`claude-code`, `agy`, `grok`, `cursor`, `muse`; `CatalogSource.USER_LISTED`) are never listed in the API: it
reads the caller's stored list for the picked sign-in (`user_listed_catalog`). After provider I/O, it rechecks
API-key credential health and removes catalog models if the credential was revoked.
A caller that serves a row from elsewhere passes it in `exclude`, and that row is
never fetched: the judge picker excludes gateway-billed judges, which list the
synced platform rows instead (ticket 441). `/judges/models?credential_id=` lists
each judge source the picked credential can enumerate with that credential
(`selected_account_catalog`, the roster's rule), so another key picked for the
whole path, or refused by the provider, never hides the judge's own list. The control
worker calls the same judge source builder to store the default list and each
selected credential's differing sources.

API `get_services` binds trusted Temporal publication verification to capable runner adapters before readiness checks.
It preserves an already supplied verifier; [runner preparation](../runbooks/worker-loop.md) owns toolchain publication.

API dependency wiring separates cold imported-trial artifact recovery from the
primary object-storage adapter. Both point at the configured CAS, while their
independent materialization semaphores keep trace browsing from occupying the
slots used by task preparation and authoring.

**Direct-API-key catalogs (ticket 191), extended to OAuth (ticket 192).**
Two provider rows enumerate live over HTTP in the API: `openai` (`GET
api.openai.com/v1/models`, feeds `qwen-coder`) and `google` (`GET
generativelanguage.googleapis.com/v1beta/models`, feeds `gemini-cli`).
`claude-code`'s list also comes from `GET api.anthropic.com/v1/models`, with the
sign-in's own key (`x-api-key`) or OAuth token (`Authorization: Bearer` plus
`anthropic-beta: oauth-2025-04-20`), but the main VM makes that call and stores the
result (below), so an Anthropic API key is not required anywhere in the path.
A provider row opts in through `catalog_credential_kinds` (`model_providers.py`):
`claude-code` lists `OAUTH_SUBSCRIPTION`, while `openai` and `google` list only
`API_KEY` and still refuse a non-API-key credential with `platform_key_missing`. `openai`/
`google` are new `access_mode=API_KEY` rows with no `harness`, so the roster's
credential-path fallback (previously `settings.credential_model_catalogs`,
now empty by default) resolves them by `(credential_provider, kind)` instead.
No API process holds a source's list across requests (2026-11-21, Code rule 13): in
`ge_core.adapters.provider_http_catalogs` a page read takes a stored row at any age,
the platform key's `platform_catalogs` row or the caller's own credential entry in
`user_cli_models`. Direct Anthropic, CheaperInference, DeepSeek, Google and OpenAI API
keys each have their own entry; opening a page asks no provider for those lists.
Paid admission follows its separate freshness rule. The platform
rows are filled at worker start and by the `POST
/settings/credentials/catalogs/refresh` action, which for a provider whose list is a stored
row, a public list or the configured gateway's provider listing fetches that list and stores it,
answering 502 when the provider does not answer, and names each provider it stored or
cleared in `cleared`, a gateway provider included once its proxy is wired. `GE_API_CATALOG_REFRESH_SECONDS` (300 s) only sets the
`fresh_until` stamped on a listing. Since
2026-10-07 the same router serves the caller's own profile (`GET`/`PUT
/settings/profile`), which touches no harness or catalog rule; its `/settings/spend-limit`
routes were removed on 2026-11-06. A
provider with neither a platform key nor a caller credential returns an empty
catalog with `reason=platform_key_missing` (a supplied-but-unusable credential
stays `credential_unusable`, as does a provider with no runnable credential in scope;
since 2026-10-23 it reads "No usable credential to list models; add or replace one in
Settings.", which fits both and no longer tells a sign-in user to add an API key), rendered by `harness-routing.ts`'s `catalogUnavailableReasonLabel`. The refresh action is admin-only.

**Stored CLI lists (2026-10-02, [ADR-0012](../adrs/adr-0012-user-model-lists-on-main-vm.md)).** The API reads each sign-in's group list from Cloud
SQL `user_cli_models`, which the main VM's `cli-model-listing` sweep writes by
running its own baked CLI ([worker loop](../runbooks/worker-loop.md)); no API process runs a
vendor CLI for a list. A group is the sign-in's user, CLI and credential kind, so one
listing serves all of a user's keys of one kind (2026-11-17). A read at the picked
release (default the newest) takes that release's group entry, and a release with no
good entry reads the group's newest list
(`max(listed_at)`), labelled with the release it was listed at, because the main
VM lists only the CLI its image bakes. For `agy` (`models_follow_account`, 2026-11-28)
a read at a picked release, on a card or at admission, adds each model and tier of the
group's current list, since the account and not the release sets agy's models
([run submission](run-submission.md)).
A group with no list at all reads
`listing` until a listing that a new or replaced sign-in, Refresh models or the
consumer's start pass queued is stored; since 2026-11-17 no read queues one. When the newest
entry failed it reads that reason, or `listing` while the group has a request queued.
A sign-in in the group's `unusable` reads `credential_unusable`, or `listing` while
the group is queued, and the group's other sign-ins read its list. `claude-code`,
`grok-build`, `cursor-cli`, `muse-code` (since 2026-11-28) and the five direct API-key rows (`openai`, `anthropic`,
`google`, `deepseek`, `cheaperinference`; `openrouter` uses the shared `platform_catalogs`
row) keep one unversioned (`*`) list per group, and registering or replacing a
gateway-only key (`cheaperinference`, `deepseek`) stores its validated catalog at `*`
without queueing a second listing (2026-11-19). `POST
/settings/credentials/{id}/models/refresh` queues a listing of each group a live
sign-in belongs to, tried with it first. No window counts refreshes (removed 2026-11-19,
ticket 41): a group keeps one waiting request however often it is asked. The durable worker queue permits
one active listing lease per principal across all stored CLI harnesses; it serves
other principals while that lease runs. Settings credentials offers Refresh models on each live sign-in, including one whose list is already good, and the launcher card does not. `se models refresh` calls the same route. The in-process CLI catalogs (`CLI_CATALOG_ADAPTERS`, the darwin
rows of `pinned_clis.toml`, `mise run clis` and the API's `cli:*` capabilities) are
gone; `build_model_catalog_service` skips `USER_LISTED` rows. The CLI the sweep runs
is baked into the control-plane image at its newest release (`ge_core/baked_clis.py`).
Since 2026-10-02 a row whose CLI lists one slug per tier (`effort_suffix_pattern`,
agy's `<base>-high|medium|low`) is folded by `parse_tab_separated` into one base whose
efforts are the tiers listed, with no default tier; agy's `reasoning_effort` binds to
them as codex's does (`launch_options_for` admits a bound constructor kwarg Harbor
renders as `--effort` itself, and marks it `required`, as every catalog-bound effort is),
so a run is `--model <base> --effort <tier>` and LiteLLM prices it by base name. The same row names where a
default run's level is read from (2026-11-09): agy states it in the slug suffix, so
`effort_for_slug` gives the tier of a suffixed slug and a bare slug has none; Claude Code, Codex and
Grok Build name session-log fields in `effort_log_fields` (see the agent roster schema). An earlier run's suffixed slug still admits through its base
(`ModelProvider.legacy_model_names`).

The [retained route matrix](../research/harbor-gateway-route-matrix.md) and
[gateway proof ledger](../research/gateway-smokes.json) contain dated evidence.
They do not prove an untested model, a changed harness revision, or a different
execution lane works. Refresh/proof commands are explicit operations; this
follow-up uses explicit local canaries against free gateway models, with outcomes
retained separately from historical records.

## Bounded OpenRouter roster and combobox (ticket 169)

OpenRouter's full catalog is too large to embed in every roster response, so
the API serves it as a bounded, searchable page instead. It is the only provider
with a search route, so it is the only list the roster pages. Every other
provider's list is embedded whole. `single_provider_catalog`
(`services/api/src/ge_api/services/model_catalogs.py`) reads one provider's catalog,
which for OpenRouter is the stored public row, and the router applies `rank_and_filter_models`
to page and search that retained snapshot without re-hitting the provider per
keystroke.

`web/src/components/agent-selector.tsx` replaced the native `<select>` for the
OpenRouter target with `openrouter-model-combobox.tsx`: a searchable combobox
that merges the embedded roster snapshot with this live, paged search. A
merged row's route badges (`direct`, `platform`) reflect what each source
currently proves — a route drops from the badge set the moment a live check
reports it unavailable *or* stale, even if the model remains reachable
through the other route; a stale live response never OR-rescues a row back
to selectable. When both the embedded snapshot and a live result carry real
metadata for the same id, the later live option's pricing and capability
fields win, so a live re-check can still correct stale price or context-
length data even when the embedded copy already had a display name. The
combobox's own search input and free-only filter stay enabled whenever live
search is reachable, even if the embedded snapshot alone has nothing
selectable; only the absence of both live search and a selectable embedded
model disables picking entirely. A failed "Show more" page keeps every
already-loaded live item and offers a retry rather than falling back to the
embedded page.

Plugin picks read on demand (STA-866, 2026-12-12). The plugin settings picker passes
`onDemandReads` to `AgentSelector`; the launchers do not, since a launch judges each own
key by its live listing. With it the selector asks `GET /settings/credentials/{id}/models` only
for a key a card names (`credentialId`), not for every own-key route of the harness: another
key's models are read when the viewer picks its route (the row read naming it, then the
listing of the key the card is then on). The combobox (`searchOnDemand`) opens on the embedded
list and starts the live search at the first query, Free only change or Show more; while the
embedded `modelCatalog` or `gatewayModels` is `truncated` it offers Show more before any
search, and pressing it runs the first page (offset 0). In-app plugin settings skip the saved-pick
delisting lookup; plugin run admission validates the model against the selected credential and
refuses an unavailable gateway model. External plugin cards and the launchers still use `useDelistedTargetConfirmation`:
a saved pick past the embedded page gets one `limit=1` lookup, and a confirmed-delisted platform
pick is refused as "no longer offered". Since STA-872 a stored plugin
card's route on each own key its picks name holds that key's whole fresh stored list, each model
under its choice id (`_own_key_route(models=True)`); `storedListings` (harness-routing.ts) hands it
to the plugin page and its selector as that key's listing, so no listing read is sent for it and a
held or in-flight one is dropped. A page of a longer list, a list not fresh or with a deadline and
an older card carry `choices` only; they and every `GET /agents` row are read as above.
A card list that is not the whole list proves no model missing (STA-872): a cut page (`truncated`), for any pick but a
Studio alias. `agentOffersByokModel` and `ownKeyRouteLacksModel` then leave the saved pick unmarked and Save and Run
unblocked by it, on the plugin page and the launchers. If the read of that list, or of an unread route's, is rejected, the
card says "<key>: The model list could not be read." A fresh listing replaces the card's list with `truncated: false`, and
a model it lacks is refused as before. Moving a native model onto a key (`targetForByokRoute`, `listedOnly`) and the
keyless provider guess (`byokModelProvider`) still count only what a list names. Launch admission
(`admit_own_key_price`) reads the provider's list itself and refuses a model that is gone with "<Provider> model is
unavailable for this credential".
A failed first search puts Show more back (the combobox clears its asked state), so pressing it asks again.
An own-key route the roster emitted unread (no freshness, models or choices, as `_own_key_route` does for a key the
card did not pick) proves no absence: `ownKeyRouteUnread` (harness-routing.ts) keeps `ownKeyRouteLacksModel` false for it and
`routeLacksModelRefusal` (target-refusal.ts) says "<key>'s model list has not loaded" until its listing lands, for
the launchers too; the refusal still blocks Save and Run, and read, unavailable and populated routes are worded as before.
Not verified here: Zero-served cards in a live database (the checks used synthetic transport).

The Settings, Workbench and benchmark pickers show one option per key and Harbor
name on a fresh gateway list. Both supported IDs find that option. A new pick uses
the roster's selection ID or, for a model only the full listing supplies, its Harbor
name. Reopening, clicking or pressing Enter on the selection keeps the saved ID,
including both `model` and `picked_model` on a plugin save. Each role keeps its own
spelling. The selected key supplies the price, availability and reasoning tiers.
When a search misses the selected row, the picker pins it without counting it as
a match. Free only still hides a paid row.

A row picked from that search on a gateway route launches on the gateway even when
it is past the embedded page (2026-10-07): `agentOffersGatewayModel` accepts a
`gateway`-marked pick that a `truncated` page has no row for, and the server admits
or refuses it.

## Historical proof and self-hosted routing

The following records retain their original dates and limitations. Consult the
current registry for admission rather than treating this prose as a live roster.

## Self-Hosted Route (ticket 144, ADR-0006)

A second gateway route. Since 2026-09-15 (principal ruling) a harness that
holds a retained platform-gateway proof (from any pin, since 2026-09-30) is admitted for
self-hosted aliases of the same wire protocol without a second canary: the
gateway and the protocol are the same, and the alias shape already sidesteps
Codex's model-name truncation. `_apply_gateway_smoke_proofs` sets
`self_hosted_smoke_proven` from either a self-hosted proof or a platform proof;
`self_hosted_smoke_model` is set only by a retained self-hosted proof. A proof's
model identity check accepts the provider Harbor's AgentInfo can see: the channel's
own, or for a verbatim model the alias prefix, which a slash-free self-hosted alias
lacks (kimi-code reports `provider: null`; live smoke 2026-09-15). A harness
with no proof of any kind still waits. Historically the route was proven per
harness and never inherited. A user's own server (LM Studio, Ollama, vLLM,
LiteLLM) is registered as platform-LiteLLM deployments under slash-free
aliases `sh-<endpoint8hex>-<slug>[-<quant>]` (`gateway_alias` in `self_hosted.py`),
which gain a trailing `-<digest>`, `sha256(model_id, quantization)[:8]`, only when
another row already holds the readable name; the alias shape sidesteps Codex's model-name truncation. `se registry smoke-gateway --harness <name> --model
sh-…` retains a proof with `provider = "self-hosted"`, which sets
`routing.self_hosted_smoke_proven` on the roster row; any connected alias of
the caller is then admitted for that harness through
`HarnessRegistryView.self_hosted_plan`.

| Harness | Protocol through the gateway | Self-hosted proof |
|---------|------------------------------|-------------------|
| goose | OpenAI-compatible | retained 2026-09-02: ace-diy task 4 on `sh-695e164a-qwen-qwen3.8-27b-401f` (recorded under the 4-hex digest then in force; today the same model's alias carries a digest only when another row holds its readable name), three runs (`912ffa89…` 0.375, `c8d13f4e…` 0.625, `e1230fb4…` 0.875), judge through the same alias, jobs recorded with dates |
| claude-code | Anthropic-compatible (`/v1/messages`, translated by LiteLLM) | not yet retained |
| codex | OpenAI Responses (`/v1/responses`) with the slash-free alias | not yet retained |
| qwen-coder, aider, trae-agent, pi | OpenAI-compatible | not yet retained |

The "not yet retained" cells record that no self-hosted proof exists for that
harness. A retained platform-gateway proof still admits it (`self_hosted_smoke_proven`,
`harness_registry.py`); with neither kind of proof the roster offers no self-hosted
alias for the harness and the settings page says so, and the launcher disables the
harness with its reason.

## Model selection feedback

The model picker keeps a separate **Selected model** summary with the full model
name and ID. A live-only selection retains its last known display name while
other result pages load; current catalog names refresh it. The name cache resets
when the caller, harness, or selected ID changes and never supplies routing or
availability facts. Disabled options announce their effective catalog refusal
reason as well as rendering it visually. The selected result carries a checkmark and selected label; hovering
or arrowing to a row uses a neutral highlight and does not change the target
until click or Enter. Rows are not tab stops: the search box moves through them with the arrow keys and scrolls
to the active one. Where that box is disabled, as over a stale gateway list, the rows stay tab stops (STA-1464). Search and Free only filter the results, while the summary
continues to show the actual target, including a paid target hidden by Free only.
Unavailable harness names stay compact in the native dropdown; the adjacent
**Harness compatibility** disclosure retains the server's full refusal and route
facts. These display changes do not change launch admission or credential routing.
The Plugins page's drop-down (below) shows each full refusal on its row and has no disclosure.

Model route labels use the roster provider name. Unpriced native API-key models
say **metered by the provider**; other unpriced options say **pricing unavailable**
rather than assuming a subscription. For a run of a package's own `start.sh`, a team
agent's card starts on the **Task default** route, which names no saved login
(`unpickedLogin`), and an unpriced model on it says nothing about who bills it.
A launcher seat can select a saved gateway key when the task's start-env response
offers it for that seat and harness. Antigravity choices use the native model family.
A usable alternate route suppresses a
refusal left over from a failed route; disabled rows retain their current reason.
Priced rows convert the server's per-token decimals to USD per million tokens,
avoiding scientific notation while preserving the server snapshot. Catalog
refusal codes render through the shared user-facing reason map.


## Harness enablement and task MCP tools (2026-09-08)

The Harbor patch adds scoped key and endpoint handoff for Hermes, Kimi CLI,
Cline, Terminus 2, Computer 1, and DSPy RLM. It also repairs the SWE-agent
workspace, MiMo provider SDK, and OpenHands installation. Native subscription
control planes remain separate from model endpoints. Copilot, Cursor, and
Rovo Dev now respect scoped credential precedence, but their GE native account
and catalog integrations still need implementation and live acceptance.

NeMo discovers the task's declared MCP tools through NAT MCP function groups
(stdio, SSE, or streamable HTTP) and uses a tool-calling workflow when those
servers exist. Tasks without MCP retain the original chat workflow. No default
shell tool is added. OpenClaw now installs the Node 24 runtime required by its
current CLI. DSPy remains a host-side RLM with task-environment bridge tools;
its scratch Python filesystem cannot produce task artifacts. Its optional DSPy
dependency and pinned Deno interpreter are included in the Batch runner image.

Gateway channel rows carry runtime-specific constraints: NeMo retains the
LiteLLM provider prefix while preserving the exact gateway model, Kimi Code
bounds output tokens to leave room for input, and SWE-agent disables its local
price-table limits for gateway runs because that table lacks gateway aliases.
The platform gateway remains responsible for metering and budget enforcement.

`cli/example/demo-mcp` supplies a real stdio MCP server with a `write_csv` tool.
Acceptance checks both the copied CSV and invocation marker, then inspects the
agent trace. A CLI exit code or a completed trial alone is insufficient. A route
proof records the Harbor source and model it ran on as provenance; since 2026-09-30
it stays valid across pin bumps and is admitted by harness and wire protocol only.
Historical ledger rows remain readable using their original mapping, so a changed
model prefix cannot invalidate every other row. The installed commit comes from `vcs_info` on
a git install, or from the build's wheel manifest on an image's wheel install, so
both admit the same proofs ([Harbor fork chain](harbor-fork-chain.md)). This canary
checks integration, not general benchmark quality or every model's capability.

No database migration is introduced. Deployment requires the updated Python
lockfile, API/worker services, and a rebuilt Batch runner image. A local image
build does not constitute a cloud rollout.


## Harbor 0.32 pin (2027-01-02)

GE pins Harbor 0.32.0 (`STA-2160`); [Harbor fork chain](harbor-fork-chain.md) names the commit and
[Harbor fork pin history](harbor-fork-pin-history.md) lists what else the move changed. For harnesses:

- **Three new agents, listed and not launchable.** `copilot-sdk`, `deepseek-harness` and `zcode` came
  with upstream 0.29. Each row is `GateKind.UNDETERMINED` with no accepted provider and a
  `gateway_blocker`. `copilot-sdk` signs in with a GitHub token, and Harbor's adapter resolves no model
  endpoint or provider key for it. The other two take an endpoint and a key, and no gateway trial has
  proven either route.
- **A blocked row also takes no saved key.** The API roster used Harbor's own default provider for any
  agent without a GE annotation. Harbor declares OpenAI for `zcode` and DeepSeek for
  `deepseek-harness`, so a saved key would have opened both. `harbor_roster.py` now uses Harbor's
  default only where `harness_accepts_provider` accepts it for that row. Across the pinned agents this
  changes those two and no other.
- **Launch options.** The Run setup guide lists the user-facing options of `copilot-sdk` and
  `deepseek-harness`. Harbor dropped the default of fabric's `telemetry`, so its row names none.
- **Traces and hosts.** `copilot-sdk` writes its events to `copilot-sdk.jsonl`, `deepseek-harness` to
  `dsh-events.jsonl` and `zcode` to `zcode.jsonl`. None of the three adds a setup host beyond the
  shared install hosts, and none lists an inference host, so the host-coverage test names all three in
  `OPAQUE`.

## Harbor 0.28 pin (2026-12-05)

GE pinned Harbor 0.28.0 at fork commit `6d793796` (`patched/v0.28.0`, harbor-patches#126,
STA-377; GE's port is STA-378), moved to `463b2365` (`harbor-patches#127`,
`F-agent-install-drift`) and `41ce858c` (`harbor-patches#128`–`#134`, `F-agent-token-gap` / `STA-521`),
`1bf9a50b` (`harbor-patches#135`, muse-code on tasks with skills and an allowlist),
`5dc6e129` (`harbor-patches#136`–`#146`; codex and opencode take Node from nvm alone on glibc),
`a97c9a32` (`harbor-patches#148`; a folder artifact keeps its own relative symlinks),
`224266b2` (`harbor-patches#149`; a changing file does not fail collection on the accepted tar warning), and moved to
`cc4caceca7dcbfc393be3259daa95d1e69bd2b26` (through `harbor-patches#152`; `#150` is the sign-in bullet below); see [Harbor fork chain](harbor-fork-chain.md) for the current pin. [Harbor fork pin history](harbor-fork-pin-history.md)
holds the error-policy, environment, install-drift, and token-reporting changes (`aider` and
`mcode` now emit ATIF `trajectory.json` and `AgentContext` usage; `swe-agent`, `hermes`, `vibe`,
and `openclaw` populate token/cache metrics from `model_stats`, session totals, unified stores,
and trailing-log / streaming-usage envelopes, updating `openclaw`'s launch command and config;
`claude-code` step total fallback and unknown resumed Claude cost; `LITELLM_MODE=PRODUCTION`;
`EgressPolicyFatalError` and `VerifierOutputParseError` fail-closed handling). For harnesses:

- **Two new agents (STA-478).** `opencode-v2` installs the official `@opencode/cli`
  2.x separately from `opencode`. Its inherited model connection and V2 provider
  config support Anthropic, Google and OpenAI. There is no fixed native credential
  provider in Harbor's definition, so the evaluation launcher still awaits a
  retained gateway smoke on beast; the registry admits only existing proven routes. The mocked launch snapshot covers separate V2 config and log paths,
  including both gateway alias shapes; it is not a live key or endpoint trial.
  `kiro-cli` sends every model to Kiro's own service with `KIRO_API_KEY`, has no base
  URL handoff and no supported GE credential provider, and stays unproven; no Kiro
  key or live trial is available. The OPAQUE host-coverage list still includes Kiro;
  V2's named providers use the existing derived endpoint hosts. V2's JSONL matches
  OpenCode's part fields but may omit `step_finish`, so the native trace row retains
  unfinished text and turn boundaries without filling absent usage, and updates the
  same tool call with later arguments. Kiro's ACP session-update stream projects
  chunks and pairs call updates by ID; its `run_command` uses `arguments.command`
  for program and read/search counts, distinct from Antigravity's `CommandLine`.
  Its ATIF
  retains reported credits, not token counts, and no dollar cost without an explicit
  credit rate. Both agents' raw log and native trajectory handling have fixture tests.
- **Rows re-quoted against the new source.** acp's evidence names
  `ACP_RUNNER_REQUESTED_MODEL`; copilot-cli's key symbol is `_resolve_auth_env`; openclaw
  accepts `google`, so the snapshot gains `openclaw | google`, which hands the CLI
  `google/model-x-1` whole with `GOOGLE_API_KEY`; fabric's evidence quotes its install-extra
  message.
- **opencode's `variant`** is now `reasoning_effort` (alias `variant`, flag `--variant`). It
  is still a free string with no catalog binding, so it stays hidden from the launcher.
- **New launch options.** `skip_install` (every installed agent) and copilot-cli's
  `enable_github_mcp_server` are denied by name, as above. The rest are user-facing and
  listed in the Run setup guide: copilot-cli's `fusion_tier`, pi's `max_output_tokens` and
  `context_window`, computer-1's `gemini_environment`, opencode-v2's `openai_api` and
  `codemode`, and kiro-cli's `reasoning_effort`.
- **A `configure()` step.** 0.28 runs `configure()` after `install()`, also when the install
  is skipped, and deerflow, goose, junie, gemini-cli, nemo-agent and openhands-sdk now write
  their config files or upload their runners there. `test_harness_launch_snapshot.py` calls
  `configure()` before `run()` so those files stay in the snapshot, and it scrubs the run id
  from upload paths.
- **Launch diffs reviewed.** 54 cases changed only in the shell's `set -o pipefail` prefix.
  claude-code, codex and opencode read the instruction from a mode-600 file in place of an
  argument or env var. copilot-cli adds `--disable-mcp-server github-mcp-server` and a
  usage-file probe. pi passes the instruction through an env var. kimi-cli's prompt pipe
  became a Python supervisor. grok-build writes its output only to its log and tails it.
  antigravity-sdk runs its runner with `uv run --script`. Every gateway launch still sends
  the gateway model whole.
- **Egress hosts.** kiro-cli's setup adds `cli.kiro.dev` and `kiro.dev`, opencode-v2's adds
  nothing beyond the shared install hosts, and muse-code adds `lookaside.facebook.com`, its
  release-manifest download in `_install_release`. Neither new agent lists an inference host.
- **Sign-ins and Grok effort (2026-12-25, `harbor-patches#150`).** antigravity-cli and
  grok-build copy their sign-in file into the container when `run()` starts and remove it when
  `run()` ends, so setup no longer places it; `install()` places only the agy binary and
  `configure()` places its MCP relay when a URL MCP server needs one. With web search denied, root
  writes agy's hooks file. Where grok-build writes the resolved connection into a model entry and
  an effort is chosen, the entry names the effort levels unless the task's config already did. The
  launch snapshot changed only in the two antigravity-cli gateway cases.

## Harbor 0.25 pin (2026-11-11)

This section is dated by the first 0.25 pin; each later move is dated in
[harbor-fork-chain.md](harbor-fork-chain.md).

GE pins Harbor 0.25.0 and RewardKit 0.2.4 at fork commit `326c62a9` (fork branch
`patched/v0.25.0`: the 83 patches of `patched/v0.24.0` replayed onto upstream v0.25.0, plus
`model-name-aliases` (harbor-patches#87), the oracle's count of skipped steps
(harbor-patches#89), three gateway route patches (harbor-patches#88), check's absolute
result path (harbor-patches#90), lint's known `[ge]` table (harbor-patches#92), a sidecar's
restored reward surviving the stale-reward cleanup (harbor-patches#91) and artifact paths
that stay under the artifacts directory (harbor-patches#93), a mounted verifier directory handed
back to the host user before the reward is read (harbor-patches#95) and no read or write through a
link swapped into the agent's bind mount (harbor-patches#96), and a judge that grades a part the
provider refused as too large in halves, a Codex home the agent can enter and a task preload Claude
Code can start under (harbor-patches#98), and a refusal, a Claude Code soft refusal included, that
scores 0 without the verifier (harbor-patches#99), and every Claude Code safety stop scoring 0,
with or without a fallback model (harbor-patches#100), provider safety stops on every harness
(harbor-patches#101) and Cursor login/lab installs (`cursor-auth-file`), and `antigravity-cli`
sealing `thinking_tokens` as `final_metrics.extra["total_reasoning_tokens"]`
(harbor-patches#102), grok-build's `context_window` option (harbor-patches#103), a regrade
that plans the network of each shared step it replays (harbor-patches#104), and a RewardKit LLM
judge whose individual requests for one rubric share one cached prefix (harbor-patches#105; GE
never calls the RewardKit runner that groups rubric parts), and muse-code seeding a `muse login`
auth.json when no `META_API_KEY` is set (harbor-patches#106), a multi-step trial's mean dividing by
the configured step count so an unrun step counts as 0 (harbor-patches#109), muse-code and
cursor-cli removing their sign-in file once the CLI ends (harbor-patches#107) and a Cursor login
file passing the job preflight with no key (harbor-patches#108)). The first 0.25 pin
was `9aa40e3f`, then `526f8804`, `64be9814`, `27daba73`, `6eec8148`, `3ed8058c`, `5c21e3b6`,
`efd01db7`, `d81a1977`, `01f41f181`, `5f779de2d`, `3aa7ede39`, `7f93db4f`, `64d7feea` and
`ac78d9da`. What moved in GE:
<!-- Each pin keeps the spelling its harbor-fork-chain.md section uses, so three run 9 characters. -->

- **Where Harbor resolves credentials.** Upstream deleted `harbor.agents.model_connection`.
  GE reads `harbor.agents.agent_auth_resolution` (`PROVIDERS`, `ModelConnectionSpec`,
  `resolve_model_connection`, `provider_aliases`) and `harbor.llms.litellm_config`
  (`litellm_client_kwargs`). `ProviderAccess` fields are `api_key_candidate_names` and
  `base_url_candidate_names`. The second module loads LiteLLM, so `exec_env.model_exec_mask`
  and `model.scoped_model_kwargs` import it inside the function; the roster imports both
  modules and must not pay for LiteLLM (`test_harbor_import_weight.py`).
- **The exec mask names cloud identities itself.** Harbor 0.25 passes AWS and Vertex
  identities to LiteLLM as arguments and no longer lists all of them on a provider row, so
  `model_exec_mask` adds `litellm_config`'s AWS and Vertex names and the
  `<PROVIDER>_BASE_URL` name Harbor falls back to (`test_model_exec_mask.py`).
- **Harbor's name for Google's API is `gemini`; ours is `google`.** 0.24 aliased `gemini` to
  `google`; 0.25 aliases `google` to `gemini`. `provider_support.harbor_provider_names()`
  returns a name with Harbor's aliases for it, `harness_accepts_provider` compares through it,
  and `credential_provider_named` uses it to find our `CredentialProvider`. It reads
  `PINNED_PROVIDER_ALIASES`, a pinned copy of Harbor's `provider_aliases()`, so the roster's
  no-Harbor fallback still translates; a registry test fails a pin move that changes the map. Rows for gemini-cli,
  antigravity-sdk and code-puppy now list `gemini`, which is what the source says.
- **Which CLIs the direct OpenRouter route runs unrecorded (#1610).** `provider_support.direct_route_records_no_provider(harness)` is true for a harness that accepts `openrouter`, whose key path is reachable and that has no custom-agent binding (a binding's port tallies its own `served_by_calls`). It reads the pinned rows and `custom_agent_binding`, so a new CLI row joins with no edit; today it holds the nine named in platform-gateway, "Serving provider". `submit_task_job` sends an order of them on the submitter's OpenRouter key through the own-key gateway route (run-submission, "own-key intent").
- **Our annotation outranks Harbor's default provider.** Harbor 0.25 declares
  `default_provider="gemini"` for antigravity-cli. agy signs in as its own provider here, so
  `_ANNOTATED_PROVIDERS` is read before `MODEL_CONNECTION.default_provider`.
- **Model names are parsed by LiteLLM.** Upstream replaced each adapter's prefix split with
  `parse_model_name`, and a name LiteLLM cannot place stays whole. The fork reads `google/x`
  as `gemini/x` and gives agy the last segment of a name with no provider
  (`antigravity/<id>`), as 0.24 did. The trial record follows the parser too: for
  `antigravity/<id>` a 0.25 trial records `model_info` as the whole name beside the
  adapter's default provider (`gemini`), where 0.24 recorded `antigravity` and `<id>`.
  `evaluation_config._native_identity` reads both forms as the row's model, so the round
  digest does not move; until 2026-11-11 it read only the 0.24 form, and 19 scored agy
  trials got no stored configuration. `test_the_record_the_pinned_harbor_writes_is_this_rows_model`
  asks the pinned Harbor what it records for every provider row with a harness. Three gateway routes changed because their adapters no
  longer drop a segment or fill a config: aider and nemo-agent send `openai/<alias>` (was
  `openai/openai/<alias>`), and grok-build sends the agent kwarg
  `model_api_format=openai_chat_completions` in place of a `grok_config` overlay, which 0.25
  keeps as the user's own entry and no longer completes. Each of the three rows keeps the
  0.24 form in `earlier_gateway_channels`, which `evaluation_config` reads a stored run under.
- **A run's own endpoint names its models.** At `9aa40e3f` claude-code and kimi-code dropped
  the first segment of a gateway model name (`openrouter/anthropic/x` reached the CLI as
  `anthropic/x`), and the gateway, whose key allows the whole alias only, answered 403. goose
  got the base URL with its `/v1` as `OPENAI_HOST`, appended `v1/chat/completions` itself and
  got 404. At `526f8804` the fork sends claude-code and kimi-code the model name whole
  whenever the run supplies an endpoint, and gives goose a host without the `/v1`, as 0.24
  did. No channel row changed, so a recorded run names its model the same way before and
  after; kimi-code's row quotes the changed source line. One 0.25 difference stays: for a
  provider-led name Harbor hands Claude Code the gateway key as `ANTHROPIC_AUTH_TOKEN` beside
  a blank `ANTHROPIC_API_KEY`, where 0.24 used `ANTHROPIC_API_KEY`. The platform gateway
  accepts either, and the trial above ran that way.
- **The table re-derives with no drift.** 36 of 57 rows had drifted and 23 accepted no
  provider. Most quoted lines were renames. Gates that changed kind: aider and grok-build no
  longer hold a provider set in source, so their rows name the same providers as branches of
  an endpoint handoff; goose's set is the module constant `_GOOSE_PROVIDERS`; opencode's
  handoff names its three providers the same way. Ten rows read their key through the model
  connection where they called `_get_env` (`key_resolution` `model_connection`, was
  `harbor_env`); both deliver our scoped key. Terminus 2, Computer-1 and DSPy RLM are
  recognised by `litellm_client_kwargs(..., explicit_env=self._extra_env)`.
- **Two routes upstream added are offered:** goose and openclaw accept OpenRouter models.
  Neither has a retained proof.
- **One new upstream agent, `fabric`,** has a fail-closed row, a live profile, an
  `OPAQUE` egress entry and the last place in `HARBOR_PINNED_NATIVE_AGENT_NAMES`. It needs Harbor's `fabric` extra, which the platform does not
  install, and it is offered no provider.
- **Launch options users see.** `disable_web_search` is offered on 34 more harnesses.
  grok-build's default for it is now off: Harbor writes `disable_web_search = true` into
  Grok's config only when the task's network policy is offline or an allowlist, where 0.24
  wrote it on every run. pi's `thinking` option is `reasoning_effort`.
- **Upstream rules that reach runs.** Built-in web tools are off on offline and allowlist
  tasks. Injected skills default to `/runtime/skills`. RewardKit's `all-pass`, `any-pass`
  and `required-pass` count a criterion as passing only at 1.0. Local runs mount logs live
  only when asked, and `local_runner` asks (`auto_mounting: true`), so the live transcript
  and an interrupted trial's logs work as before.
- **Network plan.** `resolve_trial_network_plan` takes the trial's verifier config as its
  fourth argument, and Harbor's verifier resolver reads `task_dir` to build a
  `.harborignore` filter. `compose_networks` passes both; its path check does not apply
  `.harborignore` exclusions, because a stored task tree has no host path to match them on.
- **Launches are snapshotted.** `test_harness_launch_snapshot.py` builds each installed
  agent with the model name, env and kwargs GE sends (its gateway route, on its own channel
  or its protocol's default, once with a slash-free alias and once with a provider-led name,
  and one key per accepted provider), runs it against a recording environment and compares
  every command, env and uploaded config with `tests/fixtures/harness_launches.json`. A
  Harbor update that changes what a CLI is started with is a diff to review, as
  `harness_hosts.json` is for egress. A second test fails any gateway launch that does not
  hand the CLI the gateway model whole. Through `9aa40e3f` the snapshot held only rows with
  their own channel and only the slash-free alias, so the three breaks above passed it.
  Egress hosts did not change at this pin beyond `fabric`.

Smoke proofs are kept by each deployment, and one recorded at an earlier pin keeps its
harness proven without being checked against today's mapping (ruling 2026-09-30). Real
trials through the platform gateway on 2026-11-11 (`se registry smoke-gateway`, model
`openrouter/anthropic/claude-haiku-5.5`, a task that writes one file): aider, grok-build,
openclaw, codex, opencode, mini-swe-agent, openhands, kimi-cli, cline-cli, mimo, mcode,
terminus-2 and nemo-agent completed at `9aa40e3f`; claude-code, goose and kimi-code failed
there, passed the same trial on 0.24, and pass on the fork at `526f8804`. hermes fails at its
own installer on 0.24 and 0.25 alike.

Recorded runs stay comparable across the pin: see "Controls the runner sets for itself" in
[run-outcome-classification.md](run-outcome-classification.md). The run-analysis and
benchmark-builder evals vendor the RewardKit 0.2.4 wheel built at `9aa40e3f`; `packages/rewardkit`
was identical through `3ed8058c`, but `judges.py` changed at `5c21e3b6` and is the same at
`efd01db7` and `d81a1977`, so that wheel does not carry the judge change in harbor-patches#98 and was not
rebuilt by any of these moves.

## Harbor 0.24 pin (2026-10-13)

GE pins Harbor 0.24.0 and RewardKit 0.2.1 at fork commit `3a3160a2`
(fork branch `patched/v0.24.0`; `c1212726` until 2026-10-25, `490fd982` until 2026-10-23 evening, `bbc54537` until 2026-10-14, `59a06495` until
2026-10-15, `c507634d` until 2026-10-17, `42931676`, `739a29aa`, `04f3745a` until 2026-10-18,
`870fd1c1`, `112aa97d`, `c56dab51` until 2026-10-19, and `64ad4ce5` until 2026-10-23). What moved:

- 2026-10-25, harbor-patches#46, patch `agy-cli-adapter`: the agy adapter turns agy's
  self-update off with `AGY_CLI_DISABLE_AUTO_UPDATE=true`. agy ignored the `1` it sent and
  replaced the pinned binary with its latest release mid-trial, which failed runs with exit 127.

- 2026-10-23 evening, harbor-patches#45, patch `opencode-finished-stream-exit`: an opencode run
  whose event stream ends with a `stop` step and no error event survives a non-zero exit, with a
  warning. opencode 1.18.35-1.19.4 exits 1 after a finished run outside a git repo (an unhandled
  EPIPE from its snapshot's `git check-ignore --stdin` probe), which had failed every step.

- 2026-10-23, harbor-patches#43 and #44, patch `opencode-chat-api`: a custom OpenAI base URL
  reaches opencode as Chat Completions under an `openai-chat` id on @ai-sdk/openai-compatible
  (`openai_api="responses"` keeps the old path). Its `openai` id is Responses-only, and LiteLLM's
  Responses bridge for Anthropic crashed opencode.

- 2026-10-19, harbor-patches#41, patch `grok-session-per-step`: grok-build runs each step of
  a multi-step task under its own `--session-id`. It had passed one id on every step, and grok
  refused it after the first ("Session ID … is already in use"), so every later step failed.

- 2026-10-18, harbor-patches#36, patch `prompt-cache-writes`: Harbor's LiteLLM client
  records each call's cache writes, and every Terminus-2 agent step carries them as
  `metrics.extra.cache_write_input_tokens`. A RewardKit judge on a Claude model marks its
  system prompt for caching.

- 2026-10-17, harbor-patches#34: antigravity-cli no longer refuses an effort by model
  name. Upstream allowed `minimal` and `medium` only on names containing `flash`, so
  `gemini-4-argon` at `medium`, which `agy models` lists and agy 1.4.0 runs, failed at
  agent setup after its VM booted; agy's own `--effort` check now decides.
- 2026-10-17, harbor-patches#35: one LiteLLM price resolver (`harbor/utils/litellm_pricing.py`)
  for antigravity-cli, gemini-cli, cursor-cli, vibe, codex, grok-build and the viewer. It tries
  the exact name, then the bare slug, then agy's `-low/-medium/-high` and `-thinking` stripped,
  and otherwise takes the consensus rate among `<provider>/<slug>` listings. Before this,
  `gemini-4-argon` (listed only as `gemini/…`, `vertex_ai/…`) recorded no cost.
  `ge-ingest pricing-backfill --agent <name>` prices already-ingested uncosted trials through the
  same function, labels them `harbor_context` and records the cost in each trial's usage
  summary, as ingestion does; codex is excluded because it prices per call.

- 2026-10-14, harbor-patches#31: antigravity-cli runs every step of a multi-step task.
  A multi-step trial installs the agent once and calls `run()` per step; step one's
  root lock on `~/.gemini/config/hooks.json` made every later step exit in its setup,
  and `run()` removed the seeded sign-in after each step. A later step now keeps the
  locked file, verifies it as root without changing ownership, and reseeds the token.

- Agents declare their kwargs on an `options_model` (a pydantic model that forbids
  extra keys) instead of `__init__` parameters. `launch_options` offers every scalar
  field of it, next to `CLI_FLAGS` / `ENV_VARS`: fields compiled to a flag or env var,
  and plain fields the adapter reads itself (source `agent_option`, principal's call
  on 2026-10-13, Q12). A new option in a later Harbor is offered with no edit. Harness-
  release digests and hermes' `agent_settings` are looked up there too. Built-in
  agents now refuse an unknown kwarg, and Harbor no longer defaults reasoning effort
  to `high`.
- Newly user-facing at 0.24: 74 plain fields across 25 agents (pi and terminus-2
  `max_turns`, effort on code-puppy, cursor-cli, gemini-cli, fx and terminus-2,
  `disable_web_search` on seven agents, agy's `deny_web_fetch` / `deny_web_search`,
  computer-1's window and safety settings, and others), plus claude-code
  `thinking_display`, goose `context_limit`, `max_tokens` and `reasoning_effort`,
  hermes `max_turns` and pi `thinking` up to `max`. Still hidden: the policy's denied
  names, the `dangerously_` prefix (codex's new `dangerously_bypass_hook_trust` runs
  hooks without trust), and any kwarg the agent's compaction row fills (terminus-2
  `proactive_summarization_threshold`), which stays platform-owned.
- claude-code's `reasoning_effort` no longer offers `ultracode` (upstream #3073):
  Claude Code never accepted it. Older runs recorded with it show no effort label.
- Four new upstream agents have provider rows and live profiles: code-puppy
  (anthropic, openai, openai-responses, google through `_NATIVE_PROVIDERS`), fx-dev
  (fx from the dev channel, read through fx's source), muse-code (pins provider
  `meta`, which Harbor gives no fixed endpoint, so it is in `UNRESOLVED_PROVIDERS`)
  and strands (a task-supplied factory picks the model, so it is `OPAQUE` for egress).
  None has a retained gateway proof yet.
- Harbor stopped treating `..._TOKENS` names as secrets (#2925). Runs recorded
  earlier store aider's `AIDER_MAX_CHAT_HISTORY_TOKENS` as `****`, so
  `evaluation_config` accepts either rule's redaction of the value the row sends.
- `HARBOR_PINNED_VERSION` lives in `ge_cli_core/harbor/pin.py` and is read by the
  provider table, the scaffold's `harbor_version` stamp and the quality checks. It
  sits there because the worker's Temporal workflow sandbox imports the scaffold and
  refuses the provider table's module-load `Path.resolve`.
- The API's no-Harbor fallback list is `HARBOR_PINNED_NATIVE_AGENT_NAMES`, in 0.24's
  `AgentFactory` order; a roster test fails when it drifts.

The quality checks' output-prompt digest changed because the fork's analyze patch
names the result's absolute path; rubric and prompt digests are unchanged.

## Routine pin moves at 92832cdd (2026-09-30)

GE pins Harbor and RewardKit to `92832cdde2a3ccde0338af1b59f8fed3fa097519` on the
same fork line as `104d81c8`. It adds the codex "continue until budget" loop
(harbor-patches #16) and antigravity-cli's installer payload validation (`51dfb02b`).
The four new codex `continue_*` options are declared but denied by the `continue_`
prefix in `LAUNCH_OPTION_POLICY`, so none is user-facing. Since 2026-10-02 GE sets
two of them itself through codex's `CONTINUATION_SUPPORT` row
(`ge_core.harbor.continuation`) when a task continues until budget; see
run-submission.md.

A pin bump no longer needs hand edits or re-smokes (principal ruling: the pin will
move daily). That holds for a move within one upstream release, where the push hook
runs the Harbor-reading tests on the lock change; a move to a new upstream release also runs real
gateway trials first (`okf/runbooks/harbor-update.md`, "When upstream's release
moves"). Provider rows carry no per-module digest; discovery re-derives each
row's facts from the installed Harbor and records the installed digest as
provenance, and it still refuses a pin whose derived provider, key, protocol or
blocker facts drift. Retained gateway proofs are admitted by harness and wire
protocol only, so the 39 proven harnesses stay proven and launchable at this pin.
The scaffold's pin-stamp gate is removed. Codex runs on the subscription OAuth
`auth.json`, so the loop was proven on that route, not the gateway: two FrontierSWE
flash-fs smokes on this `codex.py` resumed one session 8 and 6 times and stopped on
`max_iterations` and `below_threshold` (PR 594 cites the job directories).


## Reviewed fork wheel candidate (2026-09-09)

The candidate uses Harbor and RewardKit from private fork commit
`104d81c8e098c5604a10f609503c6536d19f7516`, independently of upstream merge timing.
Both `ge-core` and `ge-criteria` declare that same revision. The existing image
builders package its wheels; no new package registry or database migration is
required. The API/worker environment and runner/verifier images must advance
together when this candidate is released.

Copilot BYOK uses the OpenAI-compatible gateway channel with
`COPILOT_PROVIDER_API_KEY`, `COPILOT_PROVIDER_BASE_URL`,
`COPILOT_PROVIDER_TYPE=openai`, and `COPILOT_OFFLINE=true`. It removes only the
first Harbor routing segment, preserving the complete endpoint model ID.
This channel does not advertise a native OpenAI credential or GitHub subscription.
Native vendor-account authentication remains a separate acceptance path.

Terminus, Computer 1, and DSPy now resolve LiteLLM SDK keyword arguments through
Harbor's scoped helper. GE's source checks recognize that helper and still reject
a missing scoped resolver or endpoint handoff. Empty credentials/endpoints that
LiteLLM would reinterpret as host fallbacks fail before inference; nonempty
explicit overrides retain precedence. Native Computer 1 routes construct only
their vendor SDK client, so unrelated LiteLLM AWS selectors do not block them.
The follow-up also keeps scoped Kimi/Hermes aliases ahead of host credentials,
forwards scoped Vertex credential files, and redacts NeMo configuration and
cloud credential payloads from logs. Null explicit model kwargs no longer erase
scoped values or duplicate the endpoint argument.

The private integration completed independent Claude CE review plus bounded repair
verification. All 27 gateway routes have fresh successful exact-pin canaries;
[the route matrix](../research/harbor-gateway-route-matrix.md#reviewed-wheel-acceptance-at-104d81c8-2026-09-09)
records exact models, trace coverage, failed attempts, and remaining limitations.
Historical proofs are preserved and never relabeled. Local GCP/AWS runner and
verifier images contain the pinned wheels and pass runtime/source checks.
These local builds have not been published or deployed. API/worker dependencies,
proof seed, runner images, and task verifier images must advance together.

## Provider-qualified gateway catalogs — 2026-09-10

The retained smoke still proves a harness protocol, not a vendor. Once proven,
the roster can offer every platform provider whose namespace is registered and
whose catalog is available through the LiteLLM control plane. OpenRouter keeps
its historical bare selection ids; CheaperInference selections retain the
`cheaperinference/` prefix. This does not upgrade any unproven harness row.
The roster fetches operator-funded registrations only when both the gateway
lifecycle and LiteLLM client are configured. A LiteLLM catalog error is logged
and degrades to the stored OpenRouter catalog or the retained smoke model; it
does not make the roster endpoint unavailable.

## Launch options projected from Harbor declarations — 2026-09-14 (layer 1)

Each pinned Harbor agent declares its tunables as `CLI_FLAGS` / `ENV_VARS`
descriptors (`kwarg`, `type` in str/int/bool/enum, `choices`, `default`).
`ge_core.harbor.launch_options` projects them into `LaunchOption` rows per
harness and applies one policy: enum, bool and int options are user-facing by
default; free strings are not unless the provider row binds them to a catalog
field; command, path, package, install, tool, permission and cost-limit names are
denied until reviewed (`LAUNCH_OPTION_POLICY.denied_names`). Since the Harbor 0.28 pin that
includes `skip_install`, which runs the task image's own CLI outside the pinned version on
every installed agent, and copilot-cli's `enable_github_mcp_server`, which lets the agent
look up upstream repositories, issues and PRs; both stay hidden on every lane. The provider row's
`catalog_option_bindings` (codex: `reasoning_effort → efforts`) turns a bound
option into an enum over `effort_values`, and a picked catalog model narrows it
further at admission. For bounded reasoning effort, `gateway_providers` lists the registry's
credential providers (ADR-0068). For a self-hosted agent, the selected deployment's
listed tiers constrain an optional effort.
An own-key route with no fresh public list reads its key's listing, the one pricing kept
(`gateway_option_models(credential=...)`), for runs and Harbor Checks alike. Since 2026-10-28,
mini-swe-agent, swe-agent, openhands, openhands-sdk, aider and computer-1 offer
`reasoning_effort` too. Harbor declares it as a free string because each hands the value
to the model as given, so `PASSTHROUGH_CATALOG_BINDINGS` binds it to the picked model's
`efforts`, and those tiers are its only values. The binding applies only to the
agents named in `PASSTHROUGH_EFFORT_HARNESSES`, each reviewed as forwarding the value
untouched; cline-cli (folds it into `thinking`), antigravity-sdk (four Gemini levels) and
any agent a later pin adds stay hidden until reviewed. Other unbounded string options
remain hidden.
`admit_launch_options` coerces values by kind and refuses
anything undeclared, denied, mistyped or outside the model's tiers; the local
runner admits `agents[].kwargs` through it before Harbor sees them, so a Harbor
pin bump surfaces a new flag with no edit outside the policy table. Two
platform-owned groups are split off first and admitted by their own rows: a
harness's continuation kwargs, and (2026-10-04) the `sampling_<field>` kwargs of
a ported agent whose `CustomAgentBinding.run_sampling_fields` declares them. The
launcher renders a self-hosted target's sampling fields from the model's
`sampling_fields`, not from the agent's options. Studio targets combine these fields
with load controls under Save settings; Run awaits their verified apply. Other
self-hosted kinds keep the sampling-only form. Layer 2
publishes the options on the roster and accepts them at submission; layer 3
renders them generically and retires `model_effort`.

## Provider-named routes in the launcher — 2026-09-16 (PR 412)

The picker and both route dropdowns stop saying "Platform LiteLLM": LiteLLM is
orchestration, so a route reads `<Provider> · owner's key` (since 2026-11-14,
#1581; it read `<Provider> · platform key`; `ownerKeysRouteLabel`, was `platformRouteLabel`),
`<Provider> · <credential label>` (`byokRouteLabel`) or
the self-hosted server's kind and endpoint label (`selfHostedSourceLabel`). The
provider is the `provider` field the API stamps on every gateway catalog row
from `PLATFORM_GATEWAY_PROVIDERS` (`CatalogModel.provider`; review found
`openai/cheaperinference/<id>` read as OpenAI when parsed from the Harbor
name), so a new platform provider or server kind needs no picker edit. A
gateway row without a stamp (a choices-only catalog, the retained smoke model)
is filed under `PLATFORM_KEY_PROVIDER = "openrouter"`, the owner's-key route's own
provider that `gatewayModelId` already strips from the smoke model, so that
source never hides it (Codex, PR 413 r14); a row with no provider at all is
grouped under "Owner's key" (it read "Platform key"); direct and self-hosted
rows are never given a guessed provider. Picker rows are stable-sorted into groups with counted
headings -- the caller's self-hosted servers, then their own keys, then provider
catalogs -- while keyboard indices stay global. Admission and routing rules on
this page are untouched.

Source selection (2026-09-16 follow-on, PR 413): the Credential / route dropdown lists every source -- native credentials, the caller's own gateway keys, one entry per provider on the owner's keys ("OpenRouter · owner's key", "CheaperInference · owner's key") and one per self-hosted server ("Unsloth Studio · <endpoint>"); LiteLLM is never named. Choosing an entry moves the target onto that source and the picker shows only that source's rows; the dropdown sits above the model list. An unavailable source is not offered; only the run's current route stays listed, disabled with its reason (Dave, 2026-09-16). Admission and routing rules are untouched.

When a single-target picker replaces a harness, it carries the previous credential if the destination offers it as a usable native choice or own-key gateway route. A compatible credential's model read names that key; otherwise the picker uses the destination's existing default selection. Team seats, workbench runs, campaign starts and plugin picks share this selector; the benchmark launcher records a carried key as selected.

The selector judges a card from its row with the key listings it has read applied by `rosterWithListings`, whether or not its host applied them; the team seat picker's host does not (STA-1460).

Campaigns (2026-10-31): `ownRoutesOnly` narrows this dropdown to the caller's own credentials and gateway keys, keeps a refused one listed with its reason, and links to Settings when there are none. `targetLocked` holds a join's card to the campaign's setup: the harness select and remove button go, the version and options are disabled, and the model shows as text, because a joiner's catalog may not list it. Since 2026-11-14 (#1784) a route switch's refusal shows where the harness select would be, since a join has none.

Plugin picks (2026-11-12): Settings → Plugins passes `ownRoutesOnly` for every plugin pick, Harbor checks included (PR 1803), because no plugin runs on the owner's keys ([run-analysis plugin](run-analysis-plugin.md), Whose credential a run uses). A saved target on a platform route is held on the same disabled "choose your API key or sign-in…" entry, and under `ownRoutesOnly` the platform-provider entries are not counted toward showing the dropdown either.

Plugins drop-down (STA-1357, 2026-12-22; STA-1770, 2026-12-28): Settings → Plugins also passes `dropdown`, so each pick is the Harness select, a separate **Credential / route** select directly below it once a harness card is loaded, and then a **Model** button (`agent-dropdown.tsx`, `names={{ held: "Model", searched: "models" }}`) naming the chosen model or "Choose a model", with `reasoning_effort` beside it and the other launch options below. Until STA-1497 (2026-12-23) the CLI was a row inside the drop-down and the page had no Harness select; until STA-1770 (2026-12-28) Credential / route rows sat above the models inside that drop-down (`lead`, now removed from `openrouter-model-combobox.tsx`). While a picked harness is read, the Harness select already names it, the Credential / route select and Model button are disabled and Save waits (`onHarnessLoading`), because the pick still holds the harness before it; picking that earlier one again drops the read and keeps the saved model and effort. The Harness select gives an unavailable harness's full reason, and names a saved harness missing from its list as "not offered", or "unreadable" when its roster row could not be read. The Credential / route select reuses `routeOptions` / `pickRoute` / `switchingCredential` and disables itself when `routeOptions` is empty; a pick on a sign-in or key the viewer has removed reads `<label> — removed` as its disabled placeholder (STA-1464: the page reads `GET /settings/credentials?include_revoked=true` only when the saved id is not among the live ones, and that read returns the viewer's own rows alone), a pick on a platform route reads "choose your API key or sign-in…", a card with no routes reads "no credential", and any other missing route reads "choose a credential…". The Model button opens one search box over one scrolling listbox holding model rows only (`openrouter-model-combobox.tsx`), starting immediately at the top with zero credential rows; it searches live only where it already did and builds targets with the same functions as the selects (picking the current row does nothing). For every `OpenRouterModelCombobox` caller (hosted and inline), `Free only` is hidden unless `catalogSourceActive && Boolean(fetcher)` or at least one unfiltered row in the active source has `isFree === true`; the checked state is scoped to `source` (resetting when `source` changes and applying only while `offersFreeOnly` is true, so a transient catalog outage on the same source does not clear the user's filter once rows return). A saved model the list lacks stays as a disabled selected row, marked "not offered" where the selects would mark it. Run setup, team seats and the benchmark launcher keep the non-dropdown controls. A refinement's loop settings page (STA-1396) draws an agent setting the same way: a Harness select for the CLI, then the Model drop-down holding that CLI's models alone, with the effort beside it.

Loop settings, Refine and Eval use the drop-down's `onOpenChange` to defer account reads for inactive keys outside the role checks (STA-1759). See [Trace data](trace-data.md) for the model list rules. Native select controls inside the drop-down keep their arrow keys and type-ahead instead of moving focus to a row or search box.

## Harness versions — 2026-09-23

Harbor's installed agents take a `version` constructor kwarg reached through `agents[].kwargs`; it is not a documented job-config field. Of the npm-installed harnesses GE runs, `claude-code`, `codex` and `gemini-cli` install exactly the requested release, while `antigravity-cli` takes it with a per-platform digest (a GitHub release build, from Harbor `b881e89d`), `cursor-cli` downloads that lab package, and `aider` ignores it. [Harness release catalog](harness-release-catalog.md) owns which harnesses accept a pick and the synced release table. Routing and admission on this page are unchanged.

Each card reads its own full row at its picked release (`GET /agents?agent=&version=`, keyed `harness@version` by `cardRowKey`), so two cards on two releases each show the list their own read returned; a card on the default reads the newest. Since 2026-11-13 (#1784) that read also names the native sign-in or own API key of each card on the row (`credential=`, from `rowCredentials`, part of the query key), because a full read loads only the preferred choice's list, each provider's default (else newest) own key and the ones it names ([agent roster](../schemas/agent-roster.md), Lazy Picker Reads). When the user moves a card to another sign-in or another own key's route, the selector reads the card's row naming it before it changes the card (`useCredentialSwitch` in `credential-switch.ts`, moved out of `agent-selector.tsx` on 2026-11-14). The move names the cards it moved as the user's key choice (`keysChosen`), so the benchmark launcher saves each one even when it equals the key the roster filled on that card ([run submission](run-submission.md), PR 2707 IkB-). If that read offers the own key no model, the card stays as it was and the selector shows "no model available". A stored list (`user_listed`) taken at another release than the card's says so under the card (`models listed at codex 0.159.3`, from the catalog's `listed_release`), because the main VM lists only the CLI its image bakes. A kept model such a list lacks shows as a disabled row without "not offered", which the model list adds only when the key's read list or a whole native list proves it absent (PR 2700 follow-up). While a card's list reads `listing` it re-reads when the sign-in's listing is stored (a `listings:` live event), and after 120 s it says the main VM has not listed this credential's models yet (it said sign-in until 2026-11-12; an API key is listed the same way); a stalled or failed stored list says so on the card and offers no refresh control. Settings credentials offers Refresh models on each live sign-in, which calls `POST /settings/credentials/{id}/models/refresh`. A first-time sign-in's pick waits the same way before its card exists: the picker re-reads the row on each `listings:` live event and adds the card once a list lands, or says the main VM has not listed it after 120 s; a newer pick or leaving the page ends that wait. A card moved to another key keeps its model (a native pick moves onto an own key's gateway route only when that key offers it), and a card with none takes the key's first model. When a release's list lacks the card's model, the card keeps it if that list is whole and fresh, and Run names it, else takes that list's default ([agent roster](../schemas/agent-roster.md), T14b).

Where `pickHarnessVersions` is enabled, the launcher shows Version on cards whose roster entry carries `harness_versions`. The field suggests every live release and shows the last sync time when known. An admin can refresh that harness with the card's Refresh button; a typed unknown version refreshes its admitted harness once before the catalog check. An untouched card shows the newest release it loaded and sends that release as a pin (`harnessVersionsFor`), so a catalog sync between render and launch cannot silently change it. The launcher also pins an exact cataloged release typed into the field, including a recorded withdrawn release. An ordinary launch with one card for that harness can leave Version blank if there is no live default. A campaign start locks the release it freezes; a harness with no release to freeze starts an unpinned campaign.

To compare versions, select the same harness again from the Harness menu. The selector copies the card without its pin. When live suggestions exist, they and retained pins determine whether another release is available to compare. When there are no live suggestions, a successful exact-release read on an existing card enables the next card, up to the comparison limit. Each blank comparison card in that case asks for a cataloged release, and launch stays blocked until every card for that harness has an accepted pin.
Version includes the blank field's hint and any refusal in its accessible description.

Route and model changes rebuild the targets, and `carryHarnessVersions` keeps each card's pick across a rebuild that keeps the card count; an add or remove shifts the cards, so nothing is carried. A sign-in or own-key switch carries the picks of the cards as they are when its reads land, so a release picked while it reads is kept.

## Compaction settings per agent (2026-10-06)

Compaction and a model's max context are two different settings. The launch sets only an
agent's own compaction setting and never tells an agent a context size. A registry row may
state a `compaction` setting (`CompactionSetting` in `ge_core/harbor/compaction.py`): env
and kwargs templates for that agent alone, with the agent's own numbers. It is not part of
the row's gateway channel. The target is N = floor(0.9 x C), where C is the model's context
window the run's route froze: a self-hosted model's loaded length, or the length an own-key
or platform catalog lists. Values below are for C = 128,000, N = 115,200.

Each agent measures its trigger against the window it assumes for a model it does not
know, so a setting lands on N only inside a range of C. Outside the row's range the launch
sends nothing for that agent, and the run's record states no `compact_at`.

| Agent | Sent | Why it lands on N | Lands for C | Read in |
| --- | --- | --- | --- | --- |
| claude-code | env `CLAUDE_CODE_AUTO_COMPACT_WINDOW=148200` | it compacts 33,000 below that variable (20,000 held for output, 13,000 buffer); the variable has a floor of 100,000 and is capped by the 200,000 it assumes | 74,445 to 185,555 | Claude Code 2.1.292 package and its settings docs |
| codex | kwarg `config.model_auto_compact_token_limit=115200` | its own token trigger, which Codex caps at 90% of the 272,000 it assumes; through a gateway it compacts locally, since Harbor names the gateway as its own provider (harbor-patches#38) and Codex sends server-side compaction only to the built-in OpenAI one | up to 272,000 | `openai/codex` `rust-v0.160.1`, `protocol/src/openai_models.rs`; `rust-v0.162.1` `model-provider/src/capabilities.rs` |
| goose | env `GOOSE_AUTO_COMPACT_THRESHOLD=0.9` (N / 128,000) | it compacts once usage passes that share of the 128,000 it assumes; a share of 1 or more turns compaction off | up to 142,222 | `block/goose` `v1.53.0`, `crates/goose/src/context_mgmt/mod.rs` |
| terminus-2 | kwarg `proactive_summarization_threshold=884800` (1,000,000 - N) | it summarizes once fewer than that many tokens are free of the 1,000,000 Harbor assumes | up to 1,111,111 | Harbor 0.22.0 `agents/terminus_2/terminus_2.py`, `llms/lite_llm.py` |
| vibe | env `VIBE_AUTO_COMPACT_THRESHOLD=115200` | its own token trigger | any | `mistralai/mistral-vibe` `v2.26.0`, `auto_compact_threshold` |
| aider | env `AIDER_MAX_CHAT_HISTORY_TOKENS=115200` | it summarizes chat history above that count; the system prompt, repo map and files are on top, so the whole prompt is past N when it fires | any | `Aider-AI/aider` `v0.86.0`, `args.py` |
| mimo | env `MIMOCODE_COMPACTION_TRIGGER_RATIO=0.1152` (N / 1,000,000) | a share of the 1,000,000 it assumes | up to 1,111,111 | mimo 0.1.15 package, read 2026-10-07 |
| copilot-cli | env `COPILOT_BACKGROUND_COMPACTION_THRESHOLD=0.9` (N / 128,000) | a share of the 128,000 prompt tokens it assumes; it must stay under its 0.95 blocking point | up to 135,111 | copilot-cli 1.0.91 binary; the variable is undocumented |
| grok-build | env `GROK_AUTO_COMPACT_THRESHOLD_PERCENT=57` (whole percent of 200,000) | a whole percent of the 200,000 it assumes, so the trigger is up to 2,000 tokens before N | up to 222,222 | Grok CLI 1.0.46 docs (`auto_compact_threshold_percent`); the variable name is read in the binary |

Rows delivered through Harbor's `agent_settings` argument (harbor-patches#26, pinned since
2026-10-07): a mapping Harbor merges into the settings file the agent itself reads.

| Agent | Sent as `agent_settings` | Why it lands on N | Lands for C | Read in |
| --- | --- | --- | --- | --- |
| kimi-cli | `loop_control.compaction_trigger_ratio=0.99`, `loop_control.reserved_context_size=15872` (131,072 - N) | with the ratio at its maximum, it compacts when that reserve is all that is left of the 131,072 Harbor states for the model | up to 144,179 | `MoonshotAI/kimi-cli` `1.51.0`, `src/kimi_cli/config.py` (`LoopControl`) |
| kimi-code | the same two keys, reserve `146944` (262,144 - N) | the same rule, against the 262,144 it assumes when no window is stated | up to 288,358 | @moonshot-ai/kimi-code 2.1.1 |
| hermes | `compression.threshold_tokens=115200`, `compression.threshold=0.95` | its token cap decides once the ratio beside it is raised above it | up to 270,223 when it cannot probe the server | `NousResearch/hermes-agent` `v0.23.3`, `hermes_cli/config_defaults.py`, `agent/context_compressor.py` |
| pi | `compaction.reserveTokens=12800` (128,000 - N) | it compacts when that reserve is all that is left of the 128,000 it assumes | up to 142,222 | pi `v1.0.4` |
| qwen-coder | `context.autoCompactThreshold=0.576` (N / 200,000) | a share of the 200,000 it assumes, capped 33,000 below it | up to 185,555 | `QwenLM/qwen-code` `v0.25.0` |
| deerflow | `summarization.trigger=[{type: tokens, value: 115200}]` | its own token trigger | any | DeerFlow v2.1.0 |
| openhands-sdk | `condenser.max_tokens=115200` | Harbor's runner builds the SDK's summarizing condenser with that cap | any | openhands-sdk `v1.53.0` |

Not confirmed for these seven: that kimi-code reads a `config.toml` that exists before its
first run, and what hermes probes from a self-hosted server (end-to-end 115k compaction triggers
not executed in runtime tests).

Agents whose compaction cannot be set without a context size, or is fixed in the agent:

| Agent | What it does | Why no row |
| --- | --- | --- |
| opencode | compacts at `limit.input` less `compaction.reserved` (v1.18.35) | with no `limit.context` for the model its compaction is off, and that is a context size |
| cline-cli | compacts at a fixed 0.9 of the 128,000 it assumes | no setting; it lands on N only at C = 128,000 |
| mcode | compacts at fixed constants of the 200,000 it assumes, about 174,435 | no setting |
| computer-1 | compacts once fewer than a fixed 8,000 tokens are free | no setting in Harbor's `computer_1.py` |
| openclaw | `compaction.reserveTokens`, clamped between 20,000 and a quarter of the 200,000 it assumes (v2026.9.8) | it can land on N only for C from 166,667 to 200,000, and Harbor's adapter does not write that file |

Agents with no token-based compaction at all: swe-agent (ends the run at the limit),
mini-swe-agent (the run aborts), openhands (condenses by event count, or after the server
refuses), trae-agent, dspy-rlm and nemo-agent (history grows until the provider refuses).

The switch is per agent and applies on both lanes, docker and gcpbatch: both launch
through `LocalRunner`, and the gcpbatch lane ships the frozen settings in its phase
manifest and the context length in its secret payload (`run-submission.md`, "Compaction
switch").

Limits of what was read. Each value above was read in the vendor's source or package at the
version named, on 2026-10-06 and 2026-10-07, and Harbor installs these agents at their
newest release unless a version is pinned. Claude Code's row was run live on 2026-10-07
(2.1.292, a 128,000 model, 14 files of about 10,000 tokens): it compacted at 122,470 and
123,520 tokens and finished with no overflow. No other row has been run live. The roster
carries each row's range, so a card on a gateway route offers the checkbox, unticked by
default, only for a model whose listed context length the row lands on, from any provider.

The next agent costs one `compaction` entry on its row and one live run, with no code,
when Harbor already hands that agent an env value or an argument.

The shared harness selector uses the theme field border and 12px text for its fields and inline launch options. Where version picking is enabled, Version is a text field with all live catalog releases as suggestions. It keeps a previously selected version visible even when that release leaves the live catalog.

Harbor Analyze explicitly opts into retained legacy `sh-...` aliases after readmission, using the same self-hosted transport proof as canonical `self-hosted/...` names. Ordinary self-hosted plan construction still requires a canonical name. Endpoint ownership and frozen-route checks still run before cloning the route on every lane.

## Grok subscription (2026-10-19)

grok-build runs on a Grok subscription through the `grok` provider row (`xai/` model
prefix, credential provider `xai`, kind `oauth_subscription` only, run surface only).
The vaulted credential is a `grok login` session file; the trial receives it without
its refresh token as `GROK_AUTH_JSON_PATH`, and harbor-patches copies it to
`$HOME/.grok/auth.json` for each prompt and removes it when the prompt ends (`GROK_AUTH_EARLY_INVALIDATION_SECS=0`).
The platform refreshes the vault copy ([ADR-0008](../adrs/adr-0008-platform-owned-subscription-refresh.md)),
and a launch keeps at least five hours of token, the agent-phase ceiling.
The model list comes from the chat proxy's `GET /v1/models` (`GrokModelsCatalog`,
listing kind `models_api`, shared with claude-code): grok-4.7, grok-4.7-build-fast,
grok-4.6 and grok-4.5 on 2026-10-19, each with its own reasoning efforts, which the
launcher passes as `reasoning_effort`. Since 2026-12-24 a trial read puts any usable `xai`
sign-in or CLI API proxy ahead of saved OpenRouter keys, marked default or not, asks between
several with none marked, and keeps each usable key as a choice. A sign-in's token goes into
the trial's machine, so an unmarked only one is sent there when it is picked this way. With no
usable `xai` credential, a caller who holds an OpenRouter key sees grok-build's primary route
as OpenRouter (it runs `openrouter/` models too). Where the row picked a sign-in, the launcher
fills a target that already names an OpenRouter model from the default or only
key (`withSatisfyingCredential`), asks when several keys have no default (`needsKeyPick`),
and keeps the card when its own list has no model (`keysBesideSignIn`). Such a card stays on
its pick and not on the gateway's proof (`agentUsesGatewayRoute`), and an ordered run judges a
card by the provider of the key it is on (`agentUsesOrderedRoute`). On an allowlisted task
(on-demand builds since 2026-10-19, prebuilt images
since 2026-10-28) a signed-in run reaches `cli-chat-proxy.grok.com` and
`auth.x.ai`, and its installer fetches the `grok` binary from `storage.googleapis.com`
(`REVIEWED_HOSTS`, 2026-10-19). Until then every `xai/` launch on such a task was refused in
the runner with "Source builds have no host coverage for grok-build". Launches pin a grok release like codex and claude-code: the picker lists the
releases xAI's stable pointer has named since 2026-10-19 (harness-release-catalog.md).
Not covered yet: an `XAI_API_KEY` credential kind, a grok judge, and a mid-run refresh hook.

## Muse Code (2026-11-20)

Muse Code runs through the `muse` provider row: `meta/` model prefix, credential provider `meta`, and a Meta API key or a `muse login` sign-in. [muse-code-harness.md](muse-code-harness.md) holds the credential routing, the stored model list, the launch options, tasks with skills and the unpinned install.

## The effort control reads the own-key route's listing (2026-11-11)

The selector's launch option controls take the picked model's row from `pickedCatalogModel`
(`web/src/lib/launch-options.ts`), the lookup the launch gate uses; its order is stated once, in
[run submission](run-submission.md) under Launch options. The selector's own `liveModels` comes
after it. An own-key OpenRouter model the cut-short gateway page lacks now shows its tiers when
picked from the route dropdown, not only from the search box.

## A row with an own-key route lists its models (2026-11-12)

Settings › Plugins reads the roster with `plugin_picks` ([agent roster](../schemas/agent-roster.md)),
where `langgraph` is available with no catalog, no native credential path and no platform route:
only `byo_api_key` routes. The selector showed the model search for a row with a platform catalog
or a `gateway_proven` catalog, and only the search lists an own-key route's models, so that row
rendered its route list and an empty Model area. The search now shows for any row with an own-key
route (`hasOwnKeyRoute`), and lists the picked route's models. The rule is not the plugin page's
alone: an account with no platform funding gets no `gatewayModels`, so its rows with an own key
had the same empty Model area in every picker, with or without a native sign-in beside the key
(`agent-selector.test.tsx`: "lists an own-key route's models on a row with no catalog of its own"
and "... on a row that also has a native credential"). A row that already had a platform catalog
is unchanged.

## Cursor sign-in (2026-11-16)

cursor-cli runs on a Cursor account through the `cursor` provider row (`cursor/` model
prefix, credential provider `cursor`, kinds `oauth_subscription` and `api_key`, run
surface only). An API key is `CURSOR_API_KEY`. A login file is the JSON `agent login`
writes (`accessToken`, and `refreshToken` when present); the Mac CLI keeps it at
`~/.cursor/auth.json` when it writes a file, and a trial seeds it at
`~/.config/cursor/auth.json` and, since 2026-11-21, removes it once cursor-agent ends
(harbor-patches#107). Since then a login file also passes Harbor's job preflight with no
key (harbor-patches#108); before, a signed-in launch with no key was most likely refused at
job creation (production runs not checked). Listing also sets `CURSOR_AUTH_TOKEN` from that
file's `accessToken`, because a fresh home does not read a Mac keychain
(measured 2026-11-17). A key and a login file are not sent together. The
gateway stays refused: there is no base-URL seam. The model list is one sign-in's
`agent models` output, stored like the other CLI lists ([ADR-0012](../adrs/adr-0012-user-model-lists-on-main-vm.md)),
one list per group (a user's sign-ins of one kind), stored under `*` because the
account, not the binary, decides it. The control-plane image bakes the
digest-pinned package from `pinned_clis.toml` for that sweep. The ids already
name the level, so the launcher does not add `reasoning_effort`. On an allowlisted
task a signed-in run reaches `api2.cursor.sh` (a models call on 2026-11-16 connected
to an address of that host) and its installer fetches the package from
`downloads.cursor.com`. A trial with a cataloged version downloads that lab
package from `downloads.cursor.com`; with no catalog yet it still runs
`https://cursor.com/install`. The listing binary stays the digest-pinned package,
because the install script names a version and no digest. Copilot and Rovo Dev still
need their own account and catalog. Not covered: a judge, a platform refresh of the
login, and a switch that stops the CLI replacing its binary.

## Catalog harnesses in the launch selector (2026-11-30)

`GET /agents` serves the harnesses Harbor loads directly (pinned native definitions plus
direct custom-agent bindings), while `GET /agents/catalog` lists the full library
including unintegrated `okf/agents/catalog.json` research candidates. On both launch
forms (`benchmark-run-launcher.tsx` and `useTargetPick` in `run-setup.tsx` when `!pluginPicks`),
`useAgentCatalog` reads the catalog alongside the roster (since STA-470 from Zero's stored
`harnesses.catalog`, asking `/agents/catalog` only when Zero gives no answer) and `selectorVerdictsWithCatalog` in
`web/src/lib/harness-routing.ts` (via `withCatalogHarnesses`) appends any catalog entry absent from `verdicts` and
`unreadable` as a disabled `unavailable` `AgentVerdict` carrying its catalog `blockers` (or
a status-derived fallback) so `AgentSelector` shows every library harness without admitting
unadapted agents to the runtime roster; a pending or failed initial roster read with no cached
rows leaves the selector empty/disabled (while a failed refetch preserves cached verdicts and
catalog merges), and a pending or failed catalog read leaves the runtime roster intact
without blocking launch. Settings › Plugins (`pluginPicks = true`) disables the catalog read.
