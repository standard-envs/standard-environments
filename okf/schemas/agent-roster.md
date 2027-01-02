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
timestamp: "2026-10-12T00:14:40.051020+00:00"
status: stable
sources:
  - "services/api/openapi.json"
  - "packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/agents.py"
  - "services/api/src/ge_api/services/agent_catalog_reads.py"
  - "services/api/src/ge_api/services/agent_verdict_rows.py"
  - "services/api/src/ge_api/services/agent_pick_cards.py"
  - "services/api/src/ge_api/services/judge_catalogs.py"
  - "services/api/src/ge_api/services/judge_source_rows.py"
  - "services/api/src/ge_api/db/tables/judge_sources.py"
  - "services/api/migrations/versions/20261230_judge_sources.py"
  - "services/api/src/ge_api/db/tables/agent_verdicts.py"
  - "services/api/src/ge_api/services/own_key_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_proxy.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/platform_gateway_providers.py"
verified:
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:40Z"
    details: "Create with tasks (2026-10-12): the custom benchmark paragraph says the export's create body is CustomBenchmarkCreate, which may carry tasks. Nothing about the agent roster changed."
    method: "Read the added sentence against routers/custom_benchmarks.CustomBenchmarkCreate and the regenerated services/api/openapi.json. The rest of the note was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T21:49:51Z"
    details: "Attestation only (server credential check, 2026-10-10): services/api/openapi.json adds an optional repeatable allow query parameter to POST /bundles and POST /skill-overlays; nothing this note describes changed."
    method: "Server credential check (2026-10-10): searched the body for /bundles, skill-overlays, skill overlay, --allow, credential and ge push, and read each hit: none describes those routes' parameters or a credential check. Not re-read otherwise."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: openapi.json gained the /orgs routes; agent roster schemas and routes are unchanged."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T12:15:00Z"
    details: "Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; nothing this note describes changed. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; the roster and /agents are untouched. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): the embedded-page paragraph now says the launch form follows the page rule too, and that it did not before. No field of the roster contract changes. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Compaction switch (2026-10-07): per-agent compaction settings, sent only as each agent's own setting and never as a context size. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; litellm_proxy.py changed only in the self-hosted ModelRegistration payload, which this note does not describe. Earlier: Attestation only (round completion spend limit, 2026-10-06): one function renamed, behaviour unchanged. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Registration race (2026-10-05): gateway registrations became one at a time and a 'saved to the database' 500 counts as registered; this note says nothing about registration concurrency or management-call errors, so its body is unchanged. Earlier: Refusal logging (2026-10-05): LiteLlmProxyError gained a scrubbed detail field and the self-hosted refresh logs each refused model; this note states nothing about management-call errors, so its body is unchanged. Earlier: Docs folded into okf (2026-10-03): the frontmatter no longer names docs/harbor-harness-provider-matrix.md as a source and superseded document, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): effort_agent_kwarg is bound by codex and agy; the codex cold and warm timings are labelled as measured before stored CLI lists."
    method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: read 'Persisted result identity is not roster identity'; it covers the task-run batch contract, which this change does not alter. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): read the embedded-page paragraph against _ROSTER_CATALOG_PAGE_SIZE and _live_catalog in services/agents.py and agentOffersGatewayModel in harness-routing.ts; the live roster on 2026-10-07 returned 200 of 440 gateway rows for claude-code with truncated true. The rest of the note was not re-read. Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Its `credential_provider` field and LITELLM_BYOK passages describe harness and model-provider rows; services/agents.py still picks an agent's credentials by `definition.credential_provider`, which no compute provider matches. Earlier: Compaction switch (2026-10-07): read this note's compaction text against ge_core/harbor/compaction.py, the nine registry rows, jobs.py, local_runner.py, harbor_process.py and evaluation_config.py at this branch's head; the rest of the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling, reasoning and provider_default and read the hits (harness effort options, the result row columns); none describes a self-hosted registration. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): services/agents.py makes _gateway_selection_id public as gateway_selection_id with the same body, so round completion can name a gateway target the way the roster does; read the sentence on OpenRouter's bare selection ids and the gateway_models paragraphs against the function: no claim moves. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Read the note's gateway, registration and litellm_proxy passages; none describes registration concurrency or how a management-call error is classified. Earlier: Read the note's error, refusal and litellm_proxy passages; none describes how a failed gateway management call is reported. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): read the accepts_model_effort and deferred-roster timing passages against model_providers.py (codex and agy rows, USER_LISTED source). Earlier: Stored CLI lists, launcher (2026-10-02): the stored-lists section adds listed_release; read against agent-selector.tsx (pickHarness, the card's listedElsewhere and stall), harness-versions.ts (catalogIsListing, listingStalledMessage, cardRowKey), hooks.ts usePickerRoster, client.ts and agents.py listed_release."
    status: pass
stale_after: "2027-08-31"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/self-hosted-model-relay.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes: []
covers: []
---

# Schema: Agent Roster and Harness Interface Contract

## Contract Overview

`GET /agents` resolves every native harness of the pinned Harbor (46 at 0.25, 48 at 0.28, 51 at 0.32) and twelve maintained
direct policies against the caller's credential metadata and the retained
harness registry. It returns availability, an actionable refusal reason, a
model catalog, and source-backed routing facts. The default page size is 100,
which includes every current roster row; explicit `limit` and `offset` remain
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
  `gateway_proven`, or `unknown`. No catalog carries a `prefix` field. It named
  the harbor prefix for muse-code's free-text model and was removed on
  2026-11-28, when muse-code's catalog became a stored list like the other CLI
  rows'.
- `HarnessRoutingClass`: shared, adapter, subscription, credentialless, or
  unproven routing.
- `HarnessRoutingMechanism`: direct LiteLLM, resolved model connection, agent
  environment, external CLI, credentialless, or undetermined.
- `NativeAgentDefinition`: the provider, credential kinds, catalog state, and
  optional pinned-Harbor model connection for one discovered harness.

The API schema adds caller-specific credential identifiers, bounded live model
metadata, and retained proof fields. A `gateway_proven` row's `model_catalog`
and `gateway_models` merge the platform's public OpenRouter catalog, read from its
stored `platform_catalogs` row and never fetched by the roster read (the worker's
start pass and the admin Refresh write it, so the list is as old as the last of those,
and before the first write it is `provider_unavailable`; `GET /agents` reads the row on
the connection the request already holds, STA-1547), with
provider-tagged operator registrations from LiteLLM's control-plane `/model/info`,
likewise read from a stored row. CheaperInference rows keep ids such as
`cheaperinference/gpt-4.1-nano`; the prefix is part of route identity. **460:**
`GET /agents` reads every `PLATFORM_GATEWAY_PROVIDERS` row whose
`ModelProvider.catalog_public` is false (OpenRouter's public list is its own stored row)
generically (`services/agents.py:viewer_roster`, `stored_gateway_models`) on full owner trial reads with the gateway lifecycle and proxy available, and never calls the gateway:
the worker's start pass and the admin refresh store each provider's
`/model/info` listing in `gateway_platform_catalogs` under its gateway's management URL,
and `LiteLlmProxyClient` holds none. A read
returns the models as the last sync marked them (the sync marks a price older than 24
hours `cache_expired`), so a model priced fresh at the sync stays listed after its price
passes 24 hours, until the next start or admin refresh; a provider with no row yet adds
no rows. The picker (`listingExpiresAt` in `agent-selector.tsx`) marks a held credential
listing stale at its listing freshness deadline. Price age alone leaves it selectable.
A listing event triggers the next read. A newer roster observation also drops a held
credential listing and asks again once per roster read, when that listing is fresh and
timestamped and a route was observed after it (`rosterObservedAt`). This replaces a read
already asking again that began before it, and `rosterWithListings` leaves that route to
the roster until then. A live-account listing laid over a route keeps the route's own
`observedAt` when the roster saw it later, so `rosterObservedAt` still finds the newer roster
read (T14b). Stored or unknown stale and unavailable listings wait for an
event. For an unavailable live-account listing, a later-settled successful raw roster
read clears the held failure; an older request that settles late can temporarily clear
it too, until the next read or submit. A `listings:{viewer}` frame (a sweep or Refresh models
storing a group list, or a refresh queued or claimed) drops every held listing and aborts
the reads in flight, as does a reconnect or resync, which may have missed one; the first
ready replay of the subject is neither (`LiveEvents.heardRevision`, a place in one sequence of
events, so two in one millisecond still differ) and asks nothing. A read loads these rows only for a full (not
`defer_models`) read by a caller who may spend owner keys and not on a `plugin_picks` read, in
a deployment with the gateway
route lifecycle and LiteLLM proxy configured; whether a harness then lists the platform
route still depends on its retained gateway proof. A sync whose stored
rows differ sends the `platform_models` live subject, so an open roster
or judge picker re-reads instead of keeping the old rows (PR 1906)
(2026-11-14; `GET /judges/models` reads the same row); adding the `deepseek` row was the entire
roster-side change -- once synced, `deepseek/<model>` rows appear in
`model_catalog`/`gateway_models` the same way CheaperInference's do, with no
schema or route change. Only when
neither source returns usable models does the row fall back to its one retained
gateway-smoke model;
operator registrations are sorted by qualified provider model id and take
precedence over duplicate OpenRouter ids. Every registration is embedded, followed
by OpenRouter's own 200-row page. Only `GET /agents/openrouter/models` can reach a
row the page omits, and the picker lists sources from embedded rows, so a source
with no embedded row would vanish. Every other provider's own list is embedded whole
(`_live_catalog`, `_SEARCHABLE_CATALOG_PROVIDERS`), so a provider row needs no search
route to show all its models. `truncated` is set only when search reaches the rest.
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

Every runnable API key of a provider with an own-key row (CheaperInference, DeepSeek
since 460, Anthropic, OpenAI and OpenRouter since 2026-10-22, and Gradiated since STA-1082) adds one `byo_api_key`
route to each gateway-proven harness, its `provider` the key's own and its `choices` the
key's stored list, e.g. `deepseek/deepseek-flash` or `anthropic/claude-haiku-5-5`.
Since 2026-11-13 (#1784) a full read lists only the keys a `credential=<id>` names and
each provider's default key. A provider with no default key has its newest key listed
instead, because a fresh pick takes the first route, so a first pick still gets a model.
When none of a provider's listed keys offers a model, the read lists that provider's other
keys too, in one more round. Every other key's route is still offered, with empty `choices`
and no `freshness`, and costs no listing. Those keys are rechecked in one query once the
listings return, so a key revoked during the read is dropped, as a listed one is. `own_key_catalogs` in
`services/api/src/ge_api/services/own_key_catalogs.py` makes this choice and lists the keys, and
`list_agent_roster` builds the routes from what it returns. Each selected Anthropic, CheaperInference, DeepSeek, Google, Gradiated, OpenAI or OpenRouter API key reads its
own stored entry in `user_cli_models` with no page-time provider call. A missing or
failed key with no stored list remains a disabled route with its reason and no
selectable models. A transient failure leaves stored models selectable and shows
its reason. Failed non-default keys remain visible with their own reason; when every
plugin key fails, the harness shows those reasons. A successful empty list is omitted.
A refusal belongs only to that key. OpenRouter's own-key list is separate from
its native and platform routes' shared public catalog; before its first stored
listing the key stays named with reason `listing`, not a borrowed public list.
These routes are absent while the server kill switch is off. A harness that takes the
key's provider natively gets no such route for that provider: claude-code shows no
Anthropic own-key route, codex and qwen-coder no OpenAI one, the archipelago family no
OpenRouter one; their native route keeps the key. Choices are gateway selection ids, so an OpenRouter key's route offers bare ids. For a
pick that names an OpenRouter key, the web also matches the `openrouter/<id>` Harbor name against that
route (`namedRouteListsModel`); a lookup that names no key (`byokModelProvider`) matches an id-only
route against the id as written (STA-1460). The
launcher (`runTargetRefusal` in `web/src/components/run-setup.tsx`) answers a model only an
own-key route offers, picked without its key, with "Select a credential for this <provider>
model.", on every lane, except a native pick that the selected key's own catalog lists, since
OpenRouter shares `openai/` and `anthropic/` ids with those routes. The same check
(`missingOwnKeyProvider`) decides whether `resolveRunTargets` keeps the pick, so a pick the
prompt lets through is also launched. A card already on an own key is not asked for one.

On a fresh gateway list, `ownKeyModels` matches a saved ID within one credential,
harness and release. An exact `harbor_model_name` wins even when disabled. When a
key repeats the same provider ID and Harbor name, the picker follows
`admit_own_key_price` and takes the first row. That row supplies availability,
price and reasoning levels. A supplied `provider_model_id` can also select that
row if no other Harbor name claims it and the roster offers it as a choice or
embedded selection ID. A route stamped
`openrouter` also accepts that unique ID beyond the first 200 choices (STA-872).
The client keeps it as `gatewaySelectionId` when the option offers the Harbor name.
A partial page alone supplies no such match. Settings (including Harbor checks),
Workbench and benchmark launches still refuse a model removed from the key on every lane.

Since T14b a key switch keeps the card's model, and only a card with no model takes the key's
first listed one (`targetForByokRoute`, `targetForCredential` in `credential-switch.ts`). A
native pick moves onto an own key's gateway route only when that key offers it, since native
and gateway ids differ; otherwise it takes the key's first model, as before. When
the card's own key does not list its model, `runTargetRefusal` answers "<key label> does not
offer <model>; pick a model it lists or another key." ("The platform gateway" when no own key is
chosen), also when the platform gateway lists that model (PR 2688 r1, which replaced "All
ordered targets must use one credential." for a single card); a key since removed (no
own-key route, native sign-in or satisfying credential has its id) is refused
as "The selected credential is no longer available." whether or not any route offers the
model (PR 2688 r3, r5), and an own key
whose catalog could not be read is refused with that reason after its label
(`catalogUnavailableText`) instead. A gateway pick moved onto a
sign-in takes the sign-in's first model, since a gateway id is no native model. The model
dropdown shows a kept pick no option lists as a disabled row rather than displaying a listed
model the card does not hold, adding "— not offered" only where the key's read list or a whole
native list proves it absent (PR 2700 follow-up), and an own key's model combobox heads such a
pick "Selected model — not offered" (`notOffered` from `ownKeyRouteLacksModel`, which an
unreadable catalog never sets; PR 2688 r3, r5), as it heads a keyless platform-gateway pick
Run refuses because no gateway list offers it (`gatewayPickNotOffered`, never a pick past a
cut-short page; PR 2707 r1, and never from the smoke-only fallback or an unreadable list,
which `gatewayListLoaded` reads as no proof; PR 2707 r2; nor from a cut page for a pick an own key lists, nor on a row that is not available, whose own reason Run gives; PR 2707 r4). A native pick is kept and refused only
where its list is whole and fresh
(`nativeListIsWhole`, a stored user list taken at the row's own release: since PR 2688 r1 a
newest-list fallback whose `listedRelease` is another release proves nothing, though since
PR 2688 r4 a card with no model still takes its first model through `nativeListIsFresh`). There a switch to another key of the same provider,
and `targetsOnListedModels` after a release or list change, keep the pick, and Run answers "<harness>
<release> does not offer <model> with this credential; pick a model it lists." A partial or
stale native page keeps ticket 169 §2: absence never refuses, and a switch takes its first
model, as a switch to another provider's sign-in does. Run setup and the benchmark launcher
both read this refusal. Settings plugins shares the card's switch and blocks Save on it, and
since PR 2688 r1 it shows the refusal under the card even when the refused pick is dropped from
the resolved targets. The per-key listing those routes read
(`GET /settings/credentials/{id}/models`) lists an API key through its provider's own-key row
with `own_key_catalog`, the catalog the roster and admission use; before, an Anthropic key took
claude-code's CLI-listed row and read `listing` forever, hiding the route. Since
2026-11-21 that read takes the stored list wherever its source binds one and lists live
where it does not. OpenRouter account display now reads the stored key entry;
launch admission still uses a live key price. Stored credential lists do not age
out in an open picker; they change on a listing event or a newer roster read.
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

## Plugin picks read their own verdict (2026-11-12)

`GET /agents?plugin_picks=true` judges each harness as a plugin run is, for Settings › Plugins
and the Harbor checks pick. Without the flag the roster is unchanged. With it, a harness whose
pinned CLI reads its API key from a gateway channel (`plugin_runs.plugin_gateway_channel`) is
`available` when the caller holds a runnable API key the gateway can call
(`plugin_runs.own_key_gateway_pair`, the rule `_gateway_pair` admits a save and a launch by), and
the full row adds one `byo_api_key` route per such key whose catalog is fresh or that the
read did not list (#1784). Every such route `GET /agents` sends carries choices only, whatever
keys `credential` names, since its caller names keys freely and no REST reader uses a list there
(STA-872, Codex review on #3962). Only a stored card's build (`for_pick_card`, set by
`viewer_cards` alone) gives the route of each key its picks name that key's models, each under
its route choice id (`_own_key_choices`), when its list is fresh, is not a page of a longer one,
and is a stored list with no `fresh_until` (a live read's list has one and would age on a card
nothing rebuilds). Both need
`cheaperinference_byok_enabled` and a gateway, as a plugin launch does. A key the harness takes
natively is left to its credential path. With the flag those are the row's only own-key routes:
a trial's gateway proof adds none. No CLI a plugin runs is read as an
OpenRouter harness there: one with a gateway route lists the key as an own-key route, and a save
refuses it for one that takes a sign-in only (grok-build, antigravity-cli) (STA-1471). A CLI API proxy appears as a native credential
choice with its saved model list. It can coexist with the provider's other
sign-ins. Claude Code offers the Anthropic proxy and Antigravity CLI offers the
Antigravity proxy, including Claude IDs that Antigravity owns. A provider
without a dedicated CLI, such as DeepSeek, also appears on compatible launch clients.
The shared run roster, plugin and analysis proxy choices use `offers_proxy`.
Explicit job and team proxy admission use `launch_proxy_supported`. A row read in full
lists the proxies it admits and the shared picker leaves out as `named_proxies`, with the models
of one the read names, and only a team seat offers them. A plugin's row has none. Antigravity's own
proxy lists native model IDs.
The selector labels the credential and shows only known capabilities.
A Codex listing includes visible models only. ID-only listings omit image,
audio and realtime endpoints identified by the proxy catalog filter.
The flag also drops the
platform-funded route and catalog and the self-hosted catalog, whatever the caller's funding: a
plugin pick with no credential of the caller's own is never saved (`routeRefusal` on the page,
`check_pick_credential` on the API). A harness with a gateway channel, no native credential path and no such key stays
`unavailable` with the reason "<name> runs plugins on an API key the gateway can call; add one
in Settings › Credentials." The deferred read loads no catalog, so it gives that verdict from the
credentials alone. The full row needs one such key whose catalog is fresh or that the read did
not list, which it also judges by the key: with none, it stays
`unavailable` with the reason "None of your API keys lists its models right now, so <name> has
nothing to pick; check them in Settings › Credentials." A key its provider refuses can still read
usable (three of the owner's did on 2026-11-12), and the picker shows that reason when the row is
picked instead of an empty model list. `langgraph` is the case this was built for: its trial row is
unavailable, and a plugin runs it on any own key.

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
  probe. An OpenRouter-path verdict asks only whether any listed model routes through
  the harness, so this read stops checking at the first that does (STA-1492).
  The stale-endpoint re-probe is still started beside the read, which
  never waits on it: a public self-hosted endpoint counts as live only while
  its probe is under 30 minutes old, and that liveness decides some rows'
  `state`. The roster and judge-catalog queries re-read on the owner's
  `endpoints:` live event when the probe's result is stored.
- `agent=<name>` returns a one-row page for that agent, identical to its row
  in the full roster. It skips other agents' CLI catalogs (provider rows whose
  `harness` names another agent). An unknown name is a 404. With `version=`, a
  stored CLI list reads at the picked release instead of the newest. A `version`
  without `agent` is a 422. With version picking enabled, a pickable harness
  refreshes the harness once for an admitted but uncataloged release, then refuses
  it if it is still missing before reading any model list, including when it
  shares one list across releases. With version picking off, and for harnesses
  without a release row, the request follows the ordinary model-list rules.
  A version-specific user-listed catalog still checks the supplied version when
  several sign-ins leave no default model list to read (#1784).
- Since 2026-11-13 (#1784) a full read derives a choice's model list only for the
  preferred choice and each credential a repeatable `credential=<id>` names. Every other
  choice is still offered, with an empty catalog and no `reason`, and costs no provider
  fetch and queues no main-VM listing, so a read's work no longer grows with the number of
  saved keys. Own-key routes follow the same rule (see "Contract Overview" above).

The web client (`usePickerRoster` in `web/src/data/hooks.ts`) renders the
deferred list and fetches `agent=<name>` on every pick; a saved plugin pick reads
its stored card instead (see "Stored plugin-pick cards" below). The selector adds the
target only from a full row, so a default model always comes from one: the row a held
card answers with (see "A harness picked again" below), else the row that read brings.
The selector enables deferred options that depend on model data and runs those checks
when the option is picked.
Each card row's read names the native sign-in or own API key of each card on it
(`rowCredentials` in `web/src/lib/harness-versions.ts`, part of the query key), so a card on a
non-default key reads that key's list. A new card's read names the sign-in or own key the run's
cards are already on. If a switch moves the cards to another sign-in or key while that read
runs, the new card's row is read again naming the one the cards moved to, unless the row's
preferred sign-in is that one, since every read lists it. A row's own catalog is always the
preferred sign-in's list, and a named key's list is only in its `credential_choices` entry, so
the pick checks and adds the new card by the run's key's entry. It waits only while that entry is
`listing`, stops waiting when a switch moves the cards, and reads the one they moved to.
Picking an own key's route reads the
card's row naming that key first, as a sign-in switch does, and an unlisted own-key route is not
refused as having no model. When
that read offers the key no model, the card keeps its route and the pick shows "no model
available". Card removal is disabled while the read runs, because the pick finds its card by
index. If the user picks another release of that card during the read, the row is read again at
that release, naming the key, and the pick then applies.
When the user moves the cards to another sign-in (`useCredentialSwitch` in
`web/src/components/credential-switch.ts`), the selector first reads each card's row
naming it. Every card's route select is disabled until those reads arrive, and a failed read
shows as the pick refusal. The switch then applies to the cards as they are at that point,
keeping a card's model only when the new sign-in lists it; a card added meanwhile is read too,
and a release picked meanwhile is kept. On a campaign join (`targetLocked`), which shows no
harness picker, a switch's or own-key pick's refusal shows in the picker's place.
If a card added meanwhile cannot use the new sign-in, no card moves and the refusal names its
harness ("cannot run <harness>"). In a run of several cards, a gateway card the switch would make
native is refused ("ordered runs need live server models (<harness>)") when the row read at that
card's own release gives it no ordered route; a sibling release's row never answers for it.
A card the switch leaves with no model, because that
sign-in's stored list was still being made, takes the list's first model once it lands.
Every read also fills the preferred sign-in's key, unless a row landed there while it ran, so a
card that takes the preferred sign-in keeps a current row and reads nothing again. Until
2026-12-24 only a read naming no sign-in did, so on a page with one card a read naming the
replaced card's key never reached the new card (STA-1546).

**A harness picked again (2026-12-24, STA-1546).** A pick of a harness whose row the page
already holds shows its card at once, and the read runs behind it (`heldAgentModels` in
`usePickerRoster`). This holds on every page with a harness box: the task and draft pages, the
benchmark launcher, plugin settings and the team seats. The held row answers only when its read
is proved newer than the last change, the last expired key and the last failed read of the
harness: when two times are equal, the pick waits. All of these must be true; else the pick waits
for its read, as a first pick does:

- The row's own read began after the last `credentials:`, `endpoints:`, `listings:` or
  `platform_models` event this box heard, and after the box started listening. Reads and events
  share one sequence (`nextPickerReadSequence`), so a read under way when a change lands is old.
- Nothing in the tab marked it old, such as a key saved here or Refresh models.
- No read of the harness has failed since the row's own read began. The page keeps one row for
  each sign-in its reads named, and a failed read of one counts for all of them.
- The live stream is up and the server has confirmed all four subjects (`LiveEvents.hearing`).
  After a drop, the catch-up counts every held row as old.
- No key in the vault has expired since the read began. An expiry sends no event, so the click
  compares `expires_at` with the browser's clock. A sign-in whose token lapsed before the read
  does not count, because a launch refreshes it.
- The harness is `available`, its model list is there, and the read named the key the new card
  joins on, or that key is one the row lists as preferred or never offers.

The read behind changes no card's choices. A model picked meanwhile stays, and if the new row
lacks it, the card and Run say so as for any other kept model. If that read fails, the card and
Run stay as they are after the app's one retry. A 403 drops the row it asked for, as any refused
read does (`dropRefusedRows` in `web/src/lib/query-client.ts`): a card on the owner's route shows
that row, so it turns to the refusal and Run is refused, while a card on the viewer's own sign-in
or key shows the row under that key and stays. Either way the launch route still checks, and the
next pick of that harness waits.

Three changes send no event for these rows, so only the read behind and the launch route cover
them: taking away an owner's role, a public self-hosted server's last probe passing 30 minutes
(`live_until`), and the harness registry's evidence aging out (`registry_expiry`).

**Stored CLI lists (2026-10-02).** For `codex`, `claude-code` and `agy`,
`model_catalog` and each choice's catalog are the list of the picked sign-in's group
(its user, CLI and credential kind, [ADR-0012](../adrs/adr-0012-user-model-lists-on-main-vm.md))
as the main VM stored it, marked `user_listed: true` (omitted otherwise). A release with no
good list of its own reads the group's newest list, and the catalog's `endpoint` names
the release it was listed at, and the catalog carries it as `listed_release`
(omitted for claude-code's one unversioned list). With no list at all, or a failed list being listed
again, the catalog is unavailable with reason `listing`, and since 2026-11-17 no read
asks for a listing; a listing whose attempts all expired reads `listing_timed_out`. A
sign-in whose own listing was refused reads `credential_unusable`, or `listing` while
its group is queued. The group's other sign-ins read its list or `listing` if the
group only has a refusal for other sign-ins. A sign-in whose secret
the user replaced keeps reading its group's list until the listing the replacement queued
is stored. Before 2026-11-17 the replacement dropped the sign-in's lists, and the sign-in
read `listing`.
`POST /settings/credentials/{id}/models/refresh` returns `{requested: [{harness, version}]}`,
one entry per group of the sign-in that the call queued, at the group's newest listed release,
else the newest cataloged one; a revoked sign-in queues none. Since
2026-11-18 Settings credentials offers Refresh models on each live sign-in, a good
list included. The launcher card does not offer that control. The click queues the
listing and does not wait for it; a listing already in progress still updates the
card from a `listings:` live event. An empty queue is status: that sign-in has no
stored list. Each Refresh models control's accessible name includes the
sign-in or server label.
`se models refresh [--credential <id>]` calls the same route for each of the caller's
sign-ins, or the one named.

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
`services/agent_catalog_reads.py`, which always sets its freshness and timestamps. The
web tests serve two recorded rows (`web/src/data/__fixtures__/`): `junie` as
`GET /agents?defer_models=true` returned it on 2026-09-30, and `aider` dumped
from that server test with `model_dump(mode="json", exclude_unset=True)`, its
synthetic credential ids swapped for uuid4s as production issues. Measured locally against
Cloud SQL: the deferred list takes 0.27–0.35 s warm and weighs 64 KB, against
1.1 s and 467 KB for the full roster. Before the CLI lists were stored
(ADR-0012, 2026-10-02) a codex pick took 5.1 s cold (the CLI run) and 0.61 s warm;
a codex pick now reads the stored list from `user_cli_models`.

## Stored deferred verdicts (2026-12-03, STA-224)

Every account's deferred roster is also stored, one `agent_verdicts` row per harness and
context: `trial` is the `defer_models=true` read, and `plugin` is the same read with
`plugin_picks=true`. Each row holds the REST row exactly as it is sent
(`model_dump(mode="json", exclude_unset=True)`) and its place in the roster. A deferred
read replaces every catalog with an empty one (`include_models=False`), so a row holds no
catalog or price time, and a refresh that moves only the OpenRouter list's `observed_at`
changes no row. Since 2026-12-08 (STA-230 A), `GET /agents` and
`services/agent_verdict_rows.py` call `viewer_roster` in `services/agents.py` to assemble
the same `list_agent_roster` arguments, including the viewer's owner-key flag as
`may_spend_owner_keys` computes it from their role. A rebuild reads the viewer's
credentials and endpoints once for both contexts and `next_at`, passing the credentials
and one computed endpoint catalog to the builder; REST leaves both for the builder
and roster to read, and a plugin read, which lists no self-hosted model, reads no endpoint.
It reads the OpenRouter list from its stored `platform_catalogs` row.
It reads the registry through `admitted_registry` (`services/harness_registry_rows.py`),
the read `GET /agents` uses too, so a row past its 24 hours is rebuilt and saved before
a verdict reads it, except in the two cases below. That read serves the stored row while it is current, or while a
failed build is inside its 30-second retry wait. A row that is due while another rebuild
in the same process holds the lock is served as it stands (`retained_view`), with no
wait. A build that fails saves a stale view, the last snapshot marked stale with the error,
or, with no snapshot to keep, an unavailable view holding only the error; when another
process wrote the row during the build, that row is served instead (STA-383). The picker
and Vault read their own ordered verdicts and build marker together through Zero. An
initially dirty marker waits for its build, including one that produces no rows; REST
answers when the replica cannot. `GET /agents` stays available for other clients.

A viewer is rebuilt when its `agent_verdict_viewers.dirty_version` is set, by triggers
from migration `df449a680077`:

- for the owner: `users.role`, and `user_credentials` and `model_endpoints` on insert,
  delete or a change to a column the deferred read uses, and a relay heartbeat that lands
  more than `RELAY_LIVE` (3 minutes) after the one before;
- through the endpoint's owner: `endpoint_models`, including judge certification since
  STA-1920 P2;
- for every viewer: a `platform_catalogs` insert, delete or change of provider ID,
  endpoint or models, and a `gateway_platform_catalogs` insert, delete or change of
  gateway ID, provider ID or models (STA-1920 P2). A `harness_registry_snapshots`
  insert or a change of `error` or of `snapshot` outside its `generated_at`,
  `refresh_attempted_at` and `digest` shares the same mark.

Every trigger is a deferred constraint trigger (`DEFERRABLE INITIALLY DEFERRED`), so its
mark runs at the writing transaction's commit. A write that holds its transaction open
across network calls, such as `refresh_endpoint` flushing `last_probe_at` before it asks
the gateway for models, holds no marker lock meanwhile, and a mark for every viewer never
waits on it. The mark for every viewer locks the markers in `user_id` order, so two such
marks committing at once queue rather than deadlock. The worker's own marks of many viewers
(every viewer at a new deployment, and those past `next_at`) lock in the same order (STA-383).

The OpenRouter row is written at each worker start, on the admin Refresh, and by a launch
once the stored list is past `PRICE_MAX_AGE` (24 hours). A refresh of an unchanged list
stores equal JSON, because each price's time is dropped when it is the row's time, so it
marks no one. The API's next read after `MAX_SNAPSHOT_AGE_SECONDS` (24 hours) rewrites the
registry row, and so does the worker's next pass. When the harnesses are the same, the
rewrite moves only `generated_at` and the `digest` that hashes it, so it marks no one. A
failed build marks every viewer once, when it turns the row stale; a retry that fails the
same way moves only `refresh_attempted_at` and the digest. Deleting a registry row marks no
one either: `save` deletes only another image's row, a day after that row's last use.

A test records the columns the deferred read touches and checks that the triggers
watch them. `last_seen_at` is not watched as a column: a lapse
is stored as a `status` write (`relay_lapses`). Reads count a relay lapsed as soon as its
heartbeat is older than `RELAY_LIVE`, before that write, so the heartbeat that ends such a
gap marks its owner and an ordinary heartbeat marks no one. Both comparisons are strict
(`effective_status` and the revival mark use `>`), so a heartbeat exactly `RELAY_LIVE`
after the last marks no one, and no read counted that relay lapsed at that instant. The control worker
(`agent_verdict_rows` in `ge_worker/main.py`) wakes on `queue:agent-verdicts`. For each
marked viewer it builds the rows, then takes `FOR KEY SHARE` on the account's `users` row,
then `FOR SHARE` in `endpoint_id` order on the relays it can have counted lapsed (stored
`connected`, heartbeat older than `RELAY_LIVE` at that moment), and only then locks the
marker (STA-383, STA-391). That is the order an account deletion takes: the `users` row
first, then its cascade to the marker and the verdict rows. A heartbeat or refresh locks
its endpoint row and marks at commit, and the lapse pass (`reconcile_relay_lapses`) locks
its silent relays in `endpoint_id` order. So a rebuild queues behind any of them instead of
deadlocking, and a healthy relay is never locked, so its pings and refreshes never wait on a
rebuild. An account deleted during the build is gone by the time of that lock, and nothing
is written. A locked relay whose `last_seen_at` has moved since the build read it took a
heartbeat stamped under the cutoff, which marks no one, so the rebuild writes nothing and
marks the viewer again. A heartbeat that waits on the share lock dates its stamp after the
rebuild commits, past `RELAY_LIVE`, so its revival mark fires. When the marker changed during
the build, the viewer is left marked. Otherwise the worker writes only new or changed
rows, deletes rows for harnesses that are gone, clears the marker, and sets `next_at`.
`next_at` is the earliest moment a verdict changes with no write: a live endpoint's probe
ageing out (`live_until`: 30 minutes for a public URL, a day for a relay), a key reaching
`expires_at`, or a fresh registry reaching `generated_at` plus 24 hours, when the roster
refuses its routing evidence (`retained_platform_litellm_model`). At `next_at` the viewer
is marked again. Each pass reads the registry once before choosing which viewers to
rebuild, so a rebuild that changes the row marks every viewer before the pass begins, and
again after, so a registry saved in between is no older than any marker the pass took. A
registry that reaches its expiry during a pass is read again before the next viewer is
built. Each viewer's deadline is measured from the instant its expiry check used. A registry
expiry that the build crosses is therefore still stored as `next_at`, and the viewer is marked
again then. A pass that read a failed registry (stale or unavailable) stores the verdicts it
shows, as `GET /agents` does, then fails, so the worker's failure backoff (1 s doubling to
30 s) reads the registry again; that read rebuilds it once its 30-second retry wait ends.
While Harbor discovery is degraded (an agent's class failed to import, or the pinned
fallback list served), a pass reads no row and fails, and the backoff retries discovery,
run off the event loop, until it is complete; stored verdicts are never built from
degraded rows.

A stale public endpoint asks its reader for a re-probe instead of a timer. While the
viewer holds a re-probe candidate, the rebuild sets `reprobe_due` on each `trial` row
whose harness reads the self-hosted catalog (`self_hosted_smoke_proven`, with the platform
gateway available). A candidate is an unrevoked, connected public endpoint with no
`probe_reason`, probed more than 30 minutes ago: `reprobe_candidate` in
`services/endpoints.py`, the rule each re-probe checks again under the endpoint's lock.
The rebuild at that endpoint's `next_at` sets the flag once. A roster reader sends one
`POST /agents/reprobe` when it first sees a stale trial row, regardless of how many
rows carry the flag. A newly stale harness while the roster remains open asks again;
an unchanged stale flag does not, and an event during a request waits for it to finish.
A failed POST is retried twice with failure-only backoff; after three failed attempts,
a later verdict change that still has a stale row or a new open can ask again.
A successful POST sets no retry. The route queues
`reprobe_stale_endpoints` for the caller to start after its 204, through
`deps.reprobe_after_response`, the one helper `GET /agents` and `GET /judges/models` also
call. The re-probe's commit writes `last_probe_at`, `status` or `probe_reason`, all
watched, so the viewer is marked and its rebuild clears the flag. A re-probe that stands
down without writing (its claim had no time left) leaves the flag, and the next open asks
again. `plugin` rows never carry it, because a plugin pick reads no self-hosted catalog.
The judge picker asks by the same rules from the trial rows it reads beside its judge
sources (STA-1920 P3). Its form mounts two reads, and only the default one asks.

The migration marks every existing account. At its first pass, each worker process also
compares a fingerprint of its commit, registry key and the settings the verdicts read with
`agent_verdict_inputs`, and marks every viewer when the fingerprint differs or cannot be
named. When it cannot be named, the worker records an empty fingerprint and its known
catalog watch. A later known build compares its digest to the empty value and marks every
viewer again. Measured locally on 2026-12-04 against a seeded viewer (19 credentials, a public
and a relay endpoint with ten models each, the real 58-harness registry): 116 rows, and
one full rebuild took 0.14–0.28 s, one with nothing changed 0.15–0.22 s.

## Stored picker cards (STA-230, STA-1917)

The card a saved plugin pick opens on is stored too, one `agent_pick_cards` row per account
and harness, and Settings › Plugins reads it through Zero. `card` holds `row`, the item that
`GET /agents?agent=<harness>&plugin_picks=true&compact_models=true&credential=<keys>` returns,
except that since STA-872 the route of each `credential_ids` key also holds that key's whole
fresh stored list, which that GET sends as choices only; `shared_models`, that page's table of
repeated model lists; and `credential_ids`, the account's own keys its picks name for that
harness, whose model lists the row holds.

An account has a card for each harness its own `user_plugin_picks` name. An admin or dev also
has one for each harness `plugin_settings` and `plugin_role_settings` name, since only they
open a shared pick. A card is built from its account's own vault, so a shared pick that names
another admin's key shows nothing of that key.

Loop Settings, Refine and Eval read a separate `workflow` payload in the same row.
It holds the default-release row for the viewer's offered native subscription sign-ins.
The builder applies the workflow offer rule to the subscription credentials in the vault.
A workflow-only card has just that payload. When there is also a saved plugin pick,
the top-level row retains the scope of the plugin's saved keys.

A service credential choice is stored in `user_plugin_credentials`. The model-card triggers read `user_plugin_picks`, so a Linear selection does not mark the model cards.

A card's model lists are read from storage, an OpenRouter key's included, so building one asks
no provider. When a card payload fails to build, the worker logs the error and omits that
payload so its picker reads `GET /agents`. The other payloads and verdicts still land. A
database error leaves every mark set instead, and the pass retries.

`rebuild_viewer` builds an account's cards beside its verdicts and writes the changed ones in
the same transaction (`services/agent_pick_cards.py`). Every mark of `dirty_version` therefore
rebuilds cards as well. A write that changes only cards sets
`agent_verdict_viewers.cards_version` instead, because Zero publishes `dirty_version` and an
open picker empties while that is set. A proxy refresh (`852a1b2c3d4e`) marks the owner's roster
and publishes `listings:` for that owner at commit. The deferred triggers of migration
`b6d41f9c27ae` set the card marker for these writes:

- for the owner: a `user_plugin_picks` or `user_cli_models` insert or delete, a change of a
  pick's `agent` or `credential_id`, and a change of a list row's `versions` or `requested`
  apart from a sweep's `claimed_until`, `attempts` and `last_failure`;
- for every admin and dev: an insert, a delete, or a change of `agent` or `credential_id` in
  `plugin_settings` or `plugin_role_settings`;
- for each account whose own pick or stored card names the harness, every admin and dev
  when a shared pick names it, and accounts with either rebuild mark already set: a
  `harness_releases` insert or delete or a change of `published_at` or `withdrawn_at`.
  The trigger coalesces repeated rows for the same harness in the release sync transaction
  (migration `ca20e829f1a4`). STA-1920 P2 adds viewers with a non-revoked credential
  to that audience and watches `first_seen_at`. The release can change a judge's
  listing state before the viewer has a saved pick or stored model list.

A listing that adds a newly refused sign-in also dirties the owner marker in the
same transaction, withdrawing the previous cards until the rebuild.

A card mark only updates a marker that exists, since a marker without a `dirty_version` reads
as a built, empty roster. The worker's pass takes either mark. A rebuild for `cards_version`
alone builds no verdict and leaves `dirty_version`, `next_at` and the verdict rows as they are.
The two marks are checked separately under the marker's lock. A card mark that lands during a
verdict rebuild stays set for the next pass. That rebuild still writes its verdicts and cards
and clears `dirty_version`. Its cards replace the stored ones, which may name a key whose revoke
set `dirty_version`; until the next pass they may lack the change behind the card mark. Either
mark landing during a cards-only rebuild leaves all of it to the next pass.

Card marks lock the markers in `user_id` order, as the verdict marks do. A listing sweep
(`claim_listings`) and the worker's start pass (`request_unlisted_groups`) each write several
accounts' lists in one transaction, in another order. So a row trigger collects the owners in
the transaction's `ge.card_owners` setting, and the first trigger to run at commit marks them
all. The shared-pick and release marks lock every marker before they read whom to mark, so a
pick saved meanwhile is either seen or marks its owner after that commit.

A card's `harness_versions.synced_at` and its lists' and prices' `observed_at` are as of its
last rebuild: a release sync that finds nothing new marks no one.

Zero publishes a card's `user_id`, `harness` and `card`. The query `agentPickCards.own` gives an
account its own cards, and only while its marker's `dirty_version` is null, so a card from
before a key was revoked, replaced or used does not reach the page while the rebuild is due.
A `cards_version` mark hides nothing: until its rebuild the page shows the card from before the
pick, list or release changed.
`usePickerRoster` puts each card under the query key of its pick's `GET /agents` and does not
send that GET. It sends the GET when:

- the pick names a release;
- the account has no card for the harness, or this web build cannot read the one it has;
- the pick is on one of the account's keys whose list the card does not hold, as after an
  unsaved switch to another key (`cardCovers` in `web/src/lib/harness-versions.ts`). A key the
  card offers nowhere is another account's, and a GET would add nothing for it;
- Zero is off or disconnected, its read was revoked, or it shows no clean marker by its deadline.

A card's route on each key in `credential_ids` holds that key's whole fresh stored list, so the
plugin picker takes it as the key's listing (`storedListings` in `web/src/lib/harness-routing.ts`,
only when `useTargetPick` has `pluginPicks`) and sends no `GET /settings/credentials/<id>/models`
for it (STA-872). The page then judges the pick as it does once that read lands: a model the key
lists as unavailable is refused from the first render, whatever lane the plugin runs on. A read in
flight or held for that key is dropped, so it does not overlay the card. Re-listing the key writes
`user_cli_models`, which marks the card for a rebuild that Zero delivers. A route holding no list
(a page of a longer OpenRouter list, a list not fresh or with a deadline, a card built before
STA-872) is read as before. So is any row this tab read over `GET /agents` (`clientReadSequence`
set), even one naming the key after a route change: that GET sends no list, and the guard keeps
a REST row from ever counting as stored, because no listing event re-reads that row.
Run setup and the benchmark launcher take no stored lists.

A row already on the page stays until a card or a GET replaces it, and of the two the later
arrival shows. A card that arrives while its pick's GET is running cancels that GET, whose answer
may be older. A revoked Zero read removes the row before the GET. If a clean marker loses a
saved card or its credential coverage, `usePickerRoster` hides the cached Zero row
(`clientReadSequence` unset) immediately, including on a return within the one-minute TTL.
The effect removes that exact query synchronously, so its cleanup cannot delete a replacement
card while `GET /agents` is pending. A dirty marker or outage keeps the previous row.
A clean marker missing the card leaves a REST row in place. The run launcher reads no card.

The workflow picker reads a decodable payload that covers every offered native sign-in.
It skips the deferred verdict subscription.
If coverage is missing, the old schema cannot supply the payload, or the replica is
unavailable, it reads the REST row using the offered native sign-in IDs.
A complete withdrawal hides the workflow row and clears the fallback cache before
reauthorizing through REST. When that withdrawal is the account's dirty marker, the
picker gives the rebuild the shared wait deadline before it reads REST.
The picker reads API key and proxy catalogs through the owner's per-credential model
endpoint for the selected and checked credentials, and loads the rest on opening Model.
For a proxy, the endpoint applies the requested harness's model-family filter.
Durable Zero catalogs for these per-credential lists are a separate migration.

## Credential Choices (2026-09-14)

When several usable vault credentials fit an agent and none is the designated
default, the roster no longer hides the native path. Each item carries:

- `credential_choices`: every runnable credential for the agent's
  provider and kinds, preferred first, then by most recent use, then newest
  (`_offered_credentials`) — `credential_id`, `provider`,
  `kind`, `source`, `label`, `preferred`, and the
  `model_catalog` that credential path derives (the provider's live row outranks
  the credential-path settings list) when the read loads it: the preferred choice and
  each `credential=` the read names (see Lazy Picker Reads). Lists repeated across items compact through
  `shared_models` like every other catalog. A choice's `provider` can differ
  from the item's `credential_provider`: on a trial read grok-build's primary route is its own
  usable xAI sign-in or proxy (below), and otherwise the caller's OpenRouter key. The
  launcher lists such a choice beside the primary route's credentials, and
  picking it switches the target's provider, kinds and model list to that choice.
  A model row keeps the provider's native `provider_model_id` separate from
  its Harbor-qualified `harbor_model_name`; `choices` can list the latter.
  For a credential-scoped native pick, the launcher checks an absent model
  through OpenRouter search only when the selected credential is OpenRouter;
  an OpenRouter primary catalog cannot confirm an xAI choice as delisted.
- `credential_choice_required`: true when no choice is preferred. The agent is
  `available`, `satisfying_credential_id` is null, the agent-level `model_catalog`
  stays empty (nothing is selected for the caller), and the launcher refuses to
  submit a native target until one choice is on it.

- Until 2026-11-12 the roster offered at most eight credentials per agent
  (`MAX_CREDENTIAL_CHOICES`, added in PR 379 with no measured reason) and counted the
  rest in `credential_choice_overflow`; a ninth key could not be picked or have its
  model list read. The cap, the field and the launcher's count are removed (PR 1780).
  The launcher still lists only credentials the roster offers as selectable. With no cap,
  a read that derived every choice's list did one fetch or listing per key; since
  2026-11-13 (#1784) it derives only the lists it is asked for, with no limit on the count.
- OpenRouter agents follow the same rule: several usable keys and no default
  leave the agent `available` with `credential_choice_required`, each choice the
  read names carrying the public OpenRouter catalog filtered through the pinned Harbor
  route, instead of the former "revoke extras" refusal.
- On a trial read that holds for a harness with no provider of its own, or a different one
  (junie, goose, grok-build and the others that take OpenRouter models): each usable key is
  offered and none is picked. Until 2026-12-23 (STA-1471) such a row asked for a pick and
  offered no key.
- Since 2026-12-24, on a trial read any usable sign-in, key or CLI API proxy of the agent's own
  provider leads saved OpenRouter keys, marked default or not, and several with none marked ask
  (`credential_choice_required`). The keys stay choices beside it, the default or only key
  carries `preferred` (so a row can carry one `preferred` choice per provider), and that key and
  each key a read names carry the routed model list. With no usable credential of its own the
  keys lead. From 2026-12-23 (STA-1482) only a sign-in moved ahead of a key, and only when marked
  default or when no key was usable. A plugin read lists no OpenRouter key here, as before.

- Every launch surface honours the pick: the run launcher's route picker, the
  task and draft workbench (model discovery lists choice catalogs and offers a
  credential select), and the launch request itself reads the Harbor model name
  from the picked choice's catalog rather than the empty agent-level one.

- `launch_options` (2026-09-14, launch-options layer 2): the pinned Harbor
  agent's user-facing tunables, read from its `options_model` fields (since Harbor
  0.24) and `CLI_FLAGS` / `ENV_VARS` declarations and filtered by
  `LAUNCH_OPTION_POLICY`, each as `{name, kind (str|int|bool|enum), choices, default,
  source (cli_flag|env_var|agent_option), catalog_field, required, gateway_providers}`. A row with
  `catalog_field: "efforts"` takes its choices from the picked catalog model's
  `efforts` (codex and grok-build `reasoning_effort`, `required: true`), and a row with
  `catalog_field: "context_windows"` keeps `kind: "int"` with empty `choices` and `required: false`,
  taking its selectable whole-token sizes from `AgentCatalogModelRead.context_windows`
  (`grok-build` `context_window` from `GrokModelsCatalog`'s `cli-chat-proxy.grok.com/v1/models`,
  2026-11-19) and its default display
  label from `context_length`; every other row carries Harbor's
  declared choices (claude-code `reasoning_effort` up to `max`; Harbor 0.24 dropped `ultracode`,
  `max_turns`). Since 2026-10-28 a `reasoning_effort` Harbor declares as a free string
  on an agent with no provider row (mini-swe-agent, swe-agent, openhands, openhands-sdk,
  aider, computer-1) is an `enum` with `catalog_field: "efforts"` and empty `choices`:
  the picked model's tiers are its only values. cline-cli and antigravity-sdk keep theirs
  hidden (each maps effort into its own levels). `gateway_providers` lists providers
  accepting the option on a gateway route; since 2026-12-19 (ADR-0068) `reasoning_effort` lists
  every `MODEL_PROVIDERS` row's credential provider, not only `openrouter`.
  Gateway routes and native CLI proxies intersect
  reasoning choices with catalog efforts, and an option with empty `choices` takes the efforts whole.
  An empty list keeps the option native-only. Denied names (`test_cmd`, `permission_mode`, cost limits, ...)
  never appear; a harness Harbor never pinned lists none. The web maps the
  list to `AgentRosterEntry.launchOptions` and renders one control per row.
  Since 2026-12-22 a `plugin_picks` read adds a required `reasoning_effort` whose choices are the
  pinned row's `[cli.run] efforts` (OpenCode only), because Harbor types that agent's effort as a
  free string and lists no option for it (`plugin_launch_options`). The run form lists none.
  On a plugin's pick, a gateway model whose row lists no efforts takes the option's own `choices`,
  optional, when the option has no `catalog_field` (claude-code, opencode, pi); the web marks those
  picks with the client-only `AgentRosterEntry.ownLevels` (ADR-0068). The Harbor checks picker and
  the run form still show no level for such a model.
- `compaction` (2026-10-06): true when the agent's registry row states a compaction
  setting (`harness_takes_compaction`). The web maps it to `AgentRosterEntry.compaction`
  (absent when false) and shows the launch form's compaction checkbox on a card only
  when it is true and the picked self-hosted model states a context length. Each card's
  checkbox is its own; the request states `compaction: {<harness>: false}` for a card
  that is off.
- `compaction_least_context`, `compaction_most_context` (2026-10-07): the context
  lengths that row's setting lands on 90% for (`CompactionSetting`); 0 and null mean no
  bound. The web offers the checkbox only for a model whose context length is inside.
- `accepts_model_effort` (2026-09-14): true when the agent's provider row names
  a Harbor reasoning-effort kwarg (`effort_agent_kwarg`, codex and agy today), which is
  the same as a `launch_options` row bound to `efforts`. It is the alias flag
  for the `model_effort` request field; the web no longer reads it (layer 3)
  and both leave the API after one release.
- `effort_log_fields` (2026-11-09, `ModelProvider`, not on the wire): the ordered session-log
  fields that state the effort a CLI ran at when none was requested, each `<entry type>:<dotted
  path>`. Claude Code, Codex and Grok Build name them; a row with a field must name its harness, and
  `__post_init__` refuses a field that does not parse. A new CLI's level is a row, not a code change.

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
  platform-gateway proof for the same harness and protocol: same
  gateway, same wire protocol, no second canary. A proof's pin and source hash
  are recorded but not matched, so a later source edit keeps the flag (ruling 2026-09-30,
  `_apply_gateway_smoke_proofs`). `self_hosted_smoke_model` is
  the alias of a retained self-hosted proof only; it is absent when the flag
  was inherited, so it is evidence of a self-hosted run, not a restriction.
- `self_hosted_models` is present only when the harness is proven *and* the
  caller has a connected server with models; its `choices` are the aliases
  the run surface may submit as `provider_model_id` with `gateway: "litellm"`.
  It is caller-private: another user's roster never lists these aliases.
  Since 2026-09-30 an alias names the build (`…-ud-iq1-m`) and carries a
  digest only on collision; `efforts` are the tiers the server stated (Studio's
  loaded `/v1/status`), with no default when the server states none. Each model
  row names `self_hosted` as its provider. Individual and team pickers offer
  optional reasoning effort for levels the harness accepts on that alias
  ([ADR-0068](../adrs/adr-0068-reasoning-effort-on-every-gateway-route.md)).
- `/judges/models` lists the `self-hosted` source with only certified
  aliases, `credential_required: false`, and `judge_route_prefix: "openai"`.

## OpenRouter Catalog Completeness and Search (ticket 169)

The direct OpenRouter gateway (`packages/ge-core/src/ge_core/adapters/direct_openrouter_gateway.py`)
used to sort the eligible provider catalog alphabetically and return only
`models[:512]`, silently dropping every model past that cutoff while still
reporting `provider_total` and `truncated`. It now retains every eligible row,
with no row cap, so `model_catalog.truncated` at the *adapter* is always `false`.

**One bad row costs that row, never the catalog (2026-09-30).** `_normalize`
validates the envelope whole and each eligible row alone (`_catalog_model`). A
row that is not an object, whose schema fails, or whose price `_rate` or `ModelPrice`
refuses, is dropped, and one warning per refresh counts the drops and names up to ten ids.
That covers OpenRouter's `-1` router prices: `openrouter/*` routers were
always excluded by id before pricing, but `typesafe/jev-router` sits under a
publisher namespace, and on 2026-09-30 its `-1` blanked the catalog in dev and
prod (`invalid_response`). The catalog still fails closed for a body defect:
bad JSON, a duplicate key, structural bounds, oversize, the row ceiling, a
`data` that is not a list, a duplicate id (dropped rows included),
or broad drift: more rows dropped than five or a tenth of the eligible rows,
whichever is larger, fails closed so the last good catalog keeps serving stale
instead of a tiny fresh one replacing it. A dropped row is absent from the snapshot,
so `prepare_run` refuses it as unavailable, and an unpriced route never
reaches the spend check. `pricing.overrides` is still not read. CheaperInference's list
drops a bad row alone too, with no share limit (`okf/architectures/platform-gateway.md`).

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
The launch form holds the same rule from 2026-10-07 (`agentOffersGatewayModel` in
`web/src/lib/harness-routing.ts`); until then it read only the page, and a gateway
pick past it on a row with a native credential was sent as a native run and refused.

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

`AgentRosterRead.harness_versions.versions` lists every live catalog release for the harness, newest first. `newest_version` is the release a launch with no pick freezes. `synced_at` is the last successful catalog sync. The roster returns `harness_versions: null` while `GE_HARNESS_VERSIONS_ENABLED` is off, when models are deferred, or when the harness installer ignores a version. A pickable harness with an empty catalog returns an empty list and null for the other fields. The launch card uses these releases as suggestions and sends the exact version you type or select to launch admission.

When a version-specific model read returns 422, the launcher does not retry that refusal. The API attempts a refresh only for an admitted, uncataloged pick; other rejected picks do not trigger one. If the feed is unavailable, the API returns a retryable 503 instead of claiming the release is absent. For a 422 or 503, the launcher uses the harness's unversioned row to keep the fields editable and shows the error under Version. An unlocked card with a 503 offers Try again to reread the harness's cards without changing the pick; an admin's Refresh is disabled on a locked card. Launch stays disabled until the exact row loads for the chosen pick. Other errors retain the configured retry policy.

A picker with no live suggestions still accepts an exact cataloged version, including a recorded withdrawn release. An ordinary run can leave Version blank and submit without a pin when no live release exists. A campaign start requires an exact cataloged release in that case.

After the roster accepts a recorded release, the launcher can add a comparison card for another recorded release even when the live list is empty. Each card needs a valid pin before launch.

The per-agent endpoint refreshes once for an admitted missing release, then validates every exact release against the same catalog rule as launch before reading models, including for harnesses that share one model list across releases. An admin can refresh a card; a changed live list notifies open cards and the requesting card rereads even if unchanged. When the only missing data is a usable sign-in's default model list and there is no live release, a new card opens with Version editable so the user can enter a recorded release.

## Platform routes are the owner's (2026-09-25)

`list_agent_roster(..., owner_keys_routes=False)` (`platform_funded_routes` until #1581) omits the `platform` model route (the owner's keys; the wire value stays `platform` this release) and does not mark a harness gateway-proven through it. The web reads a route as the caller's own key when it carries a `credential_id` (`isByokRoute`), so `funding_route` stays on the wire but no reader depends on it. A harness left with no route reads "This harness runs only on the owner's own key." (since 2026-11-14, #1581; it read "...on the platform key, which is the owner's.")

Since 2026-12-24 the retained gateway proof of a CLI with its own provider no longer makes it
`available` to every caller: it takes the owner, or a runnable API key of the caller's own that the
gateway can call (`routable_keys`; on a plugin read, a key a save admits). A full row needs a
route for such a key: a key whose list was read and holds no model has none, while one whose list
cannot be read keeps its route, which says why. So a
member with no credential reads codex, claude-code and grok-build as unavailable, with the reason its own
credential path gives, instead of a card whose launch the server refuses.

A non-owner outside `local` also gets `gateway_models: null`: the launcher offers that catalog before any `byo_api_key` route, so leaving it in would default the pick to the owner's key.

## OpenAPI export and custom benchmarks (2026-09-30)

`openapi.json` includes the custom benchmark, fork and private-version routes and
`custom_benchmark_id` on run groups. It also declares the admin harness-release refresh
route; the agent roster schemas are unchanged.

The export also declares [owned-version append](../datasets/custom-benchmarks.md#owned-generated-tasks), with `AppendOwnedTasks` and `OwnedTaskReference`. Since 2026-10-12 the create body is `CustomBenchmarkCreate`, which may carry `tasks`, a list of `OwnedTaskReference`.

## Stored judge sources (STA-1920 P2)

`GET /judges/models` and the control worker call `build_judge_catalogs`. The route
queues stale endpoint re-probes to run after the response, then overlays the
requested credential's sources on the default list in provider order.

`judge_sources` keys each row by viewer, credential and source ID. The default
uses an empty credential key. A selected UUID gets a row when its source differs
from the default. Account, proxy and endpoint models stay in the viewer's payload.
The worker stores default model lists from the deployment's platform catalogs and
owner-authorized gateway catalogs by provider in `judge_shared_models`. The
matching default viewer source carries the reference.
The worker updates a shared array when its projected models differ, and removes
viewer rows whose source or credential no longer has a payload.

Either rebuild mark can change judge sources. `rebuild_viewer` checks both
generations under its account, relay and marker lock order and writes the judge
rows in the transaction that clears matched marks. The deployment fingerprint
includes the gateway address used to find its catalog. The Zero query
`judgeSources.own` (STA-1920 P3) returns rows only while `dirty_version` and
`cards_version` are both null, and reaches a shared list through the requesting
viewer's own source row ([zero display sync](../architectures/zero-display-sync.md)).

At control-worker startup, `agent_verdict_inputs` records OpenRouter and the configured
stored platform providers the judge builder reads. It also records the platform-billed
judge providers at the selected gateway address. The deferred catalog triggers compare
both old and new keys against that watch for inserts, deletes and changes to watched
columns. A missing or null provider list keeps the deployment-wide mark during rollout.
An empty gateway provider list records that the deployment reads no gateway catalog.
Startup and those triggers take the catalog watch lock ([ADR-0054](../adrs/adr-0054-deferred-settlement-lock-order.md))
before locking any viewer markers.
