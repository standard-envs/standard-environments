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
timestamp: "2026-09-24T09:15:00Z"
status: stable
sources:
  - "docs/harbor-harness-provider-matrix.md"
  - "packages/ge-core/src/ge_core/models/model_providers.py"
verified:
  by: "controller"
  at: "2026-09-24T09:15:00Z"
  method: "harness versions PR 491 review 3 (2026-09-24): another card of a pickable CLI is offered only while it has fewer cards than listed releases; sentence updated; agent-selector test red then green. Earlier: harness versions PR 491 review (2026-09-24): the picker and same-CLI second card now need AgentSelector's pickHarnessVersions (set only by the benchmark launcher) and a non-empty release list, and a pick is carried only across a rebuild that keeps the card count. Paragraph rewritten; agent-selector and harness-versions tests red then green. Earlier: harness versions layer 3a (2026-09-24): agent-selector.tsx renders a version picker on each card whose roster entry carries harness_versions (web/src/components/harness-version-picker.tsx), allows a second card for such a harness, and keeps each card's pick when route or model controls rebuild the targets; new paragraph in 'Harness versions'. Routing and admission unchanged; read against both components, agent-selector tests green. Earlier: harness versions layer 2 (2026-09-23): the /agents roster gains harness_versions per pickable harness (see okf/schemas/agent-roster.md); routing and admission on this page unchanged. Earlier: harness versions layer 1 (2026-09-23): new closing section pointing at harness-release-catalog.md for which installers honor Harbor's version kwarg; routing and admission on this page unchanged. Earlier: PR 487 round 1 (2026-09-23): credentialListingRefusal matches a listed model by provider id or Harbor name, since a native target stores the provider's own id; read against lib/harness-routing.ts. Earlier: ticket 488 (2026-09-23): credential_models_catalog answers listing_unsupported for a row that names no catalog kind, and credentialListingRefusal does not refuse on it; read against services/model_catalogs.py and lib/harness-routing.ts. Earlier: ticket 442 (2026-09-23): routers/settings.py `_read` adds default_max_concurrency to each credential row; the route-select paragraph (the GET /credentials rows the judge picker reads) stays accurate -- unaffected. Earlier: ticket 441 (2026-09-23): surface_catalogs gained an exclude kwarg folded into the only set it passes to ModelCatalogService.catalogs; the judge router excludes gateway-billed judge rows (judge_billed_by_platform_gateway), so a stored CheaperInference key no longer triggers an account /models fetch that was discarded. Sentence added to the catalog-service paragraph; the agent roster caller is unchanged. Re-read against services/model_catalogs.py and routers/judges.py. Earlier: ticket 460 lane: a stored DeepSeek key adds a byo_api_key route like CheaperInference's under the same switch and Harbor channel; the paragraph saying DeepSeek had no route was replaced. Read against services/agents.py and jobs.py. Earlier: ticket 460: DeepSeek added as the second LITELLM_BYOK ModelProvider row, run-surface only, no byo_api_key route (no credential_provider enum migration written -- see okf/architectures/platform-gateway.md). See that note for the full generalization (provider_sync.py, env_for). services/api roster/credentials/jobs/judges suites and ge-core model-providers/credential suites green, ruff and mypy clean. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425: CheaperInference's provider row now serves the judge surface too, with its judge route reviewed as openai/cheaperinference/<slug> (proved live against the dev gateway); 423: harness-routing.ts's studioLoadRefusal no longer refuses an unloaded Studio target and gained studioLoadNotices/studioLoadNoticeText; the harness/model matrix this doc describes is unchanged.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 422 / PR 425 (rebased onto #423, 2026-09-17T13:07:04Z): a queued job whose dataset image is still publishing holds (pending_image_publish_*), the worker rechecks and defers or fails non-retryably on timeout/failed/incomplete; retries and frozen replacements inherit the hold via pending_publish_hold; api jobs/run_groups 354 and worker 95 green; then as before: ticket 424 / PR 423 (rebased onto #421 and #422, 2026-09-17T01:42:12Z): per-credential priced listings force the user's own key, fetch admission-fresh, prefer the direct provider row; the picker fetches once per credential, drops rows a fresh listing no longer names, disables an unavailable credential's route and blocks Launch on it in both the benchmark launcher and the task-page run form (credentialListingRefusal); web 961 passed, api credential-models 8 passed; then as before: ticket 421 (head 284c4684, 2026-09-16T23:37:46Z): the task and draft workbench 'Set up a run' form renders the shared AgentSelector for one target (maxTargets=1, a pick at the cap replaces the harness), the old model-first selects, bindDiscoveryOption and modelDiscoveryOptions are deleted, and an unloaded Studio pick blocks Run with a Settings pointer; six red-then-green RTL tests, agent-selector/workbench/run-setup/harness-routing/combobox suites 261 green, eslint and tsc clean; then as before: PR 419 restack on 413 (head 455ea5e5, 2026-09-16T22:23:12Z): the on-read endpoint re-probe rows (roster and judge routes re-probe stale public endpoints under one read deadline) carried over the merged picker note unchanged; then as before: PR 413 r15 (head 7eab3b33, 2026-09-16T22:15:30Z): the normative unstamped-row rule now states the platform-key default the r14 code applies (Codex P2, doc-only, no code change); then as before: PR 413 r14 (head 59b29071, 2026-09-16T22:02:04Z): an unstamped platform catalog row is filed under the platform key's provider in the source list, the route dropdown and the row filter (Codex P2, one red-then-green test; two tests updated to the new rule); agent-selector, combobox, model-search and harness-routing suites 205 green, eslint and tsc clean; then as before: PR 413 r12 (head e3a231c7, 2026-09-16T21:29:58Z): platform provider sources derive from the roster, the live catalog is owned by the transport, the searching note is scoped, a live-only id is never a platform pick (Codex P1 x3, P2 x2); full web suite 1675 green; then as before: PR 413 r11 (head 6b1986e6, 2026-09-16T21:02:15Z): unavailable sources are omitted from the route dropdown, only the run's current route stays disabled with its reason (Dave: only present when available); full web suite 1658 green; then as before: PR 413 r10 (head 325dac1f, 2026-09-16T20:58:48Z): self-hosted entries move every ordered target and judge peers; BYOK sources derive from modelRoutes; an unavailable current pick is not reused; duplicate BYOK labels carry an id tail (Codex P1 x3, P2 x2); full web suite 1658 green; then as before: PR 413 r9 (head 5a02c857, 2026-09-16T20:47:06Z): writer self-review of the route/source matrix; the direct source is created from the agent's credential as well as its rows, so an empty native catalog no longer exposes platform rows under the native credential; full web suite 1654 green; then as before: PR 413 r8 (head 2592dda5, 2026-09-16T20:41:03Z): the direct picker source is derived from the roster's native catalog so a live outage empties rather than drops it; the fallback selects filter by the chosen route source (Codex P1/P2); full web suite 1653 green; then as before: PR 413 r7 (head 1cf8ea35, 2026-09-16T20:30:07Z): self-hosted route entries disabled with their probe reason when nothing is selectable; the picker's active row is keyed by source (Codex P2 x2); full web suite 1651 green; then as before: PR 413 r6 (head cd379fe3, 2026-09-16T20:16:48Z): the live-error and stale-catalog status notes are gated on the active OpenRouter source like the outage banner (Codex P2); picker suites 137 green; then as before: PR 413 r5 (head 881a95bc, 2026-09-16T20:08:57Z): the caller's own credential is a picker source distinct from the platform key (a platform-only row never shows under the native credential), duplicate self-hosted labels carry the endpoint id tail; full web suite 1648 green; then as before: PR 413 r4 (head 07d2c6c2, 2026-09-16T19:56:02Z): Codex round 3 fixed with a red-then-green test each: live OpenRouter picks keep their route, a provider entry moves every ordered target to its own model and is disabled when a peer cannot run it or it has no selectable model, the OpenRouter outage banner is scoped to the OpenRouter source; full web suite 1646 green; then as before: PR 413 r3 (head b6e5e24f, 2026-09-16T19:41:34Z): chips replaced by the route dropdown per Dave ('just add to this'): one entry per platform provider and per self-hosted server beside the caller's keys, no Platform LiteLLM entry; choosing one moves the target and filters the picker through a source prop; route block above the model list; full web suite 1641 passed, type-check and lint clean; then as before: PR 413 r2 (head 74ed5e27, 2026-09-16T19:22:10Z): full web suite 1641 passed after the review fixes (source chips survive a no-match query, Show more gated to the live source, duplicate-label tails, source-aware status count, roving toolbar focus); evidence recorded after the fixes, per Codex P1; then as before: picker source chips: one pressed-state chip per provider group above the list (All / Unsloth Studio / CheaperInference / OpenRouter) filters the rows to that source; derived from the same rowGroup data as the headings, no routing rule changed (web suite 1637 green); then as before: PR 412 r1: provider now read from the API's CatalogModel.provider stamp (review F1: openai/cheaperinference/<id> parsed as OpenAI); unstamped rows read 'Platform key'; then as before: PR 412: launcher picker and route labels name the provider, not the gateway -- rows grouped self-hosted / own keys / provider catalogs with counted headings; platformRouteLabel, byokRouteLabel and catalogModelProvider added to harness-routing.ts; no admission or routing rule changed (web suite 1631 green); then as before: attested 2026-09-16: studio-load layer 2 added optional endpoints/onLoadStudioModel props to agent-selector.tsx and a pure studioLoadRefusal helper to harness-routing.ts; harness admission and routing rules are untouched; then as before: PR 398 r3: live self-hosted smoke sweep on Unsloth Studio (38 agents, one at a time) and the provider identity rule it corrected; then as before: self-hosted admission inherits a platform gateway proof of the same protocol (test_a_platform_gateway_proof_admits_self_hosted_aliases_for_that_harness; core, roster and CLI registry suites green); then as before: PR399 artifact-storage dependency wiring: API startup reuses the existing public store by default or builds one configured original-store adapter; artifact routes receive that adapter and preserve projected fallback on failed original probes. No harness/provider selector or explicit on-demand image policy changes. The 3,667-test affected gate passed before main integration, and both current-head API CI shards passed. Prior attestation: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: API dependency wiring gives imported-trial artifact and live-trajectory recovery a dedicated storage adapter with leased cache admission; current-main agent reasoning-effort selection and launch plumbing are preserved. Focused storage, stream, and startup checks pass; prior roster, BYO gateway, model-price, and catalog verification remains unchanged. Earlier (main): Ticket 461 (2026-09-22): `routers/settings.py` gained `GET`/`PUT /settings/spend-limit`, the caller's own per-run gateway cap (null clears it); no harness, provider or catalog rule changed. Read against `routers/settings.py` and `schemas.py` `SpendLimitRead`. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425: CheaperInference's provider row now serves the judge surface too, with its judge route reviewed as openai/cheaperinference/<slug> (proved live against the dev gateway); 423: harness-routing.ts's studioLoadRefusal no longer refuses an unloaded Studio target and gained studioLoadNotices/studioLoadNoticeText; the harness/model matrix this doc describes is unchanged.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 422 / PR 425 (rebased onto #423, 2026-09-17T13:07:04Z): a queued job whose dataset image is still publishing holds (pending_image_publish_*), the worker rechecks and defers or fails non-retryably on timeout/failed/incomplete; retries and frozen replacements inherit the hold via pending_publish_hold; api jobs/run_groups 354 and worker 95 green; then as before: ticket 424 / PR 423 (rebased onto #421 and #422, 2026-09-17T01:42:12Z): per-credential priced listings force the user's own key, fetch admission-fresh, prefer the direct provider row; the picker fetches once per credential, drops rows a fresh listing no longer names, disables an unavailable credential's route and blocks Launch on it in both the benchmark launcher and the task-page run form (credentialListingRefusal); web 961 passed, api credential-models 8 passed; then as before: ticket 421 (head 284c4684, 2026-09-16T23:37:46Z): the task and draft workbench 'Set up a run' form renders the shared AgentSelector for one target (maxTargets=1, a pick at the cap replaces the harness), the old model-first selects, bindDiscoveryOption and modelDiscoveryOptions are deleted, and an unloaded Studio pick blocks Run with a Settings pointer; six red-then-green RTL tests, agent-selector/workbench/run-setup/harness-routing/combobox suites 261 green, eslint and tsc clean; then as before: PR 419 restack on 413 (head 455ea5e5, 2026-09-16T22:23:12Z): the on-read endpoint re-probe rows (roster and judge routes re-probe stale public endpoints under one read deadline) carried over the merged picker note unchanged; then as before: PR 413 r15 (head 7eab3b33, 2026-09-16T22:15:30Z): the normative unstamped-row rule now states the platform-key default the r14 code applies (Codex P2, doc-only, no code change); then as before: PR 413 r14 (head 59b29071, 2026-09-16T22:02:04Z): an unstamped platform catalog row is filed under the platform key's provider in the source list, the route dropdown and the row filter (Codex P2, one red-then-green test; two tests updated to the new rule); agent-selector, combobox, model-search and harness-routing suites 205 green, eslint and tsc clean; then as before: PR 413 r12 (head e3a231c7, 2026-09-16T21:29:58Z): platform provider sources derive from the roster, the live catalog is owned by the transport, the searching note is scoped, a live-only id is never a platform pick (Codex P1 x3, P2 x2); full web suite 1675 green; then as before: PR 413 r11 (head 6b1986e6, 2026-09-16T21:02:15Z): unavailable sources are omitted from the route dropdown, only the run's current route stays disabled with its reason (Dave: only present when available); full web suite 1658 green; then as before: PR 413 r10 (head 325dac1f, 2026-09-16T20:58:48Z): self-hosted entries move every ordered target and judge peers; BYOK sources derive from modelRoutes; an unavailable current pick is not reused; duplicate BYOK labels carry an id tail (Codex P1 x3, P2 x2); full web suite 1658 green; then as before: PR 413 r9 (head 5a02c857, 2026-09-16T20:47:06Z): writer self-review of the route/source matrix; the direct source is created from the agent's credential as well as its rows, so an empty native catalog no longer exposes platform rows under the native credential; full web suite 1654 green; then as before: PR 413 r8 (head 2592dda5, 2026-09-16T20:41:03Z): the direct picker source is derived from the roster's native catalog so a live outage empties rather than drops it; the fallback selects filter by the chosen route source (Codex P1/P2); full web suite 1653 green; then as before: PR 413 r7 (head 1cf8ea35, 2026-09-16T20:30:07Z): self-hosted route entries disabled with their probe reason when nothing is selectable; the picker's active row is keyed by source (Codex P2 x2); full web suite 1651 green; then as before: PR 413 r6 (head cd379fe3, 2026-09-16T20:16:48Z): the live-error and stale-catalog status notes are gated on the active OpenRouter source like the outage banner (Codex P2); picker suites 137 green; then as before: PR 413 r5 (head 881a95bc, 2026-09-16T20:08:57Z): the caller's own credential is a picker source distinct from the platform key (a platform-only row never shows under the native credential), duplicate self-hosted labels carry the endpoint id tail; full web suite 1648 green; then as before: PR 413 r4 (head 07d2c6c2, 2026-09-16T19:56:02Z): Codex round 3 fixed with a red-then-green test each: live OpenRouter picks keep their route, a provider entry moves every ordered target to its own model and is disabled when a peer cannot run it or it has no selectable model, the OpenRouter outage banner is scoped to the OpenRouter source; full web suite 1646 green; then as before: PR 413 r3 (head b6e5e24f, 2026-09-16T19:41:34Z): chips replaced by the route dropdown per Dave ('just add to this'): one entry per platform provider and per self-hosted server beside the caller's keys, no Platform LiteLLM entry; choosing one moves the target and filters the picker through a source prop; route block above the model list; full web suite 1641 passed, type-check and lint clean; then as before: PR 413 r2 (head 74ed5e27, 2026-09-16T19:22:10Z): full web suite 1641 passed after the review fixes (source chips survive a no-match query, Show more gated to the live source, duplicate-label tails, source-aware status count, roving toolbar focus); evidence recorded after the fixes, per Codex P1; then as before: picker source chips: one pressed-state chip per provider group above the list (All / Unsloth Studio / CheaperInference / OpenRouter) filters the rows to that source; derived from the same rowGroup data as the headings, no routing rule changed (web suite 1637 green); then as before: PR 412 r1: provider now read from the API's CatalogModel.provider stamp (review F1: openai/cheaperinference/<id> parsed as OpenAI); unstamped rows read 'Platform key'; then as before: PR 412: launcher picker and route labels name the provider, not the gateway -- rows grouped self-hosted / own keys / provider catalogs with counted headings; platformRouteLabel, byokRouteLabel and catalogModelProvider added to harness-routing.ts; no admission or routing rule changed (web suite 1631 green); then as before: attested 2026-09-16: studio-load layer 2 added optional endpoints/onLoadStudioModel props to agent-selector.tsx and a pure studioLoadRefusal helper to harness-routing.ts; harness admission and routing rules are untouched; then as before: PR 398 r3: live self-hosted smoke sweep on Unsloth Studio (38 agents, one at a time) and the provider identity rule it corrected; then as before: self-hosted admission inherits a platform gateway proof of the same protocol (test_a_platform_gateway_proof_admits_self_hosted_aliases_for_that_harness; core, roster and CLI registry suites green); then as before: PR399 artifact-storage dependency wiring: API startup reuses the existing public store by default or builds one configured original-store adapter; artifact routes receive that adapter and preserve projected fallback on failed original probes. No harness/provider selector or explicit on-demand image policy changes. The 3,667-test affected gate passed before main integration, and both current-head API CI shards passed. Prior attestation: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: API dependency wiring gives imported-trial artifact and live-trajectory recovery a dedicated storage adapter with leased cache admission; current-main agent reasoning-effort selection and launch plumbing are preserved. Focused storage, stream, and startup checks pass; prior roster, BYO gateway, model-price, and catalog verification remains unchanged. Earlier (main): ticket 462 (2026-09-22): re-read against packages/ge-core/src/ge_core/harbor/agy_models.py, models/model_providers.py, models/model_shapes.py and adapters/model_catalogs.py -- agy's model catalog moved from a frozen list to a live `agy models` CLI enumeration (new AgyCliCatalog beside CodexCliCatalog); this note's harness/provider-matrix and catalog_option_bindings description (codex is the example row) is unaffected, agy still binds no launch option. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425: CheaperInference's provider row now serves the judge surface too, with its judge route reviewed as openai/cheaperinference/<slug> (proved live against the dev gateway); 423: harness-routing.ts's studioLoadRefusal no longer refuses an unloaded Studio target and gained studioLoadNotices/studioLoadNoticeText; the harness/model matrix this doc describes is unchanged.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 422 / PR 425 (rebased onto #423, 2026-09-17T13:07:04Z): a queued job whose dataset image is still publishing holds (pending_image_publish_*), the worker rechecks and defers or fails non-retryably on timeout/failed/incomplete; retries and frozen replacements inherit the hold via pending_publish_hold; api jobs/run_groups 354 and worker 95 green; then as before: ticket 424 / PR 423 (rebased onto #421 and #422, 2026-09-17T01:42:12Z): per-credential priced listings force the user's own key, fetch admission-fresh, prefer the direct provider row; the picker fetches once per credential, drops rows a fresh listing no longer names, disables an unavailable credential's route and blocks Launch on it in both the benchmark launcher and the task-page run form (credentialListingRefusal); web 961 passed, api credential-models 8 passed; then as before: ticket 421 (head 284c4684, 2026-09-16T23:37:46Z): the task and draft workbench 'Set up a run' form renders the shared AgentSelector for one target (maxTargets=1, a pick at the cap replaces the harness), the old model-first selects, bindDiscoveryOption and modelDiscoveryOptions are deleted, and an unloaded Studio pick blocks Run with a Settings pointer; six red-then-green RTL tests, agent-selector/workbench/run-setup/harness-routing/combobox suites 261 green, eslint and tsc clean; then as before: PR 419 restack on 413 (head 455ea5e5, 2026-09-16T22:23:12Z): the on-read endpoint re-probe rows (roster and judge routes re-probe stale public endpoints under one read deadline) carried over the merged picker note unchanged; then as before: PR 413 r15 (head 7eab3b33, 2026-09-16T22:15:30Z): the normative unstamped-row rule now states the platform-key default the r14 code applies (Codex P2, doc-only, no code change); then as before: PR 413 r14 (head 59b29071, 2026-09-16T22:02:04Z): an unstamped platform catalog row is filed under the platform key's provider in the source list, the route dropdown and the row filter (Codex P2, one red-then-green test; two tests updated to the new rule); agent-selector, combobox, model-search and harness-routing suites 205 green, eslint and tsc clean; then as before: PR 413 r12 (head e3a231c7, 2026-09-16T21:29:58Z): platform provider sources derive from the roster, the live catalog is owned by the transport, the searching note is scoped, a live-only id is never a platform pick (Codex P1 x3, P2 x2); full web suite 1675 green; then as before: PR 413 r11 (head 6b1986e6, 2026-09-16T21:02:15Z): unavailable sources are omitted from the route dropdown, only the run's current route stays disabled with its reason (Dave: only present when available); full web suite 1658 green; then as before: PR 413 r10 (head 325dac1f, 2026-09-16T20:58:48Z): self-hosted entries move every ordered target and judge peers; BYOK sources derive from modelRoutes; an unavailable current pick is not reused; duplicate BYOK labels carry an id tail (Codex P1 x3, P2 x2); full web suite 1658 green; then as before: PR 413 r9 (head 5a02c857, 2026-09-16T20:47:06Z): writer self-review of the route/source matrix; the direct source is created from the agent's credential as well as its rows, so an empty native catalog no longer exposes platform rows under the native credential; full web suite 1654 green; then as before: PR 413 r8 (head 2592dda5, 2026-09-16T20:41:03Z): the direct picker source is derived from the roster's native catalog so a live outage empties rather than drops it; the fallback selects filter by the chosen route source (Codex P1/P2); full web suite 1653 green; then as before: PR 413 r7 (head 1cf8ea35, 2026-09-16T20:30:07Z): self-hosted route entries disabled with their probe reason when nothing is selectable; the picker's active row is keyed by source (Codex P2 x2); full web suite 1651 green; then as before: PR 413 r6 (head cd379fe3, 2026-09-16T20:16:48Z): the live-error and stale-catalog status notes are gated on the active OpenRouter source like the outage banner (Codex P2); picker suites 137 green; then as before: PR 413 r5 (head 881a95bc, 2026-09-16T20:08:57Z): the caller's own credential is a picker source distinct from the platform key (a platform-only row never shows under the native credential), duplicate self-hosted labels carry the endpoint id tail; full web suite 1648 green; then as before: PR 413 r4 (head 07d2c6c2, 2026-09-16T19:56:02Z): Codex round 3 fixed with a red-then-green test each: live OpenRouter picks keep their route, a provider entry moves every ordered target to its own model and is disabled when a peer cannot run it or it has no selectable model, the OpenRouter outage banner is scoped to the OpenRouter source; full web suite 1646 green; then as before: PR 413 r3 (head b6e5e24f, 2026-09-16T19:41:34Z): chips replaced by the route dropdown per Dave ('just add to this'): one entry per platform provider and per self-hosted server beside the caller's keys, no Platform LiteLLM entry; choosing one moves the target and filters the picker through a source prop; route block above the model list; full web suite 1641 passed, type-check and lint clean; then as before: PR 413 r2 (head 74ed5e27, 2026-09-16T19:22:10Z): full web suite 1641 passed after the review fixes (source chips survive a no-match query, Show more gated to the live source, duplicate-label tails, source-aware status count, roving toolbar focus); evidence recorded after the fixes, per Codex P1; then as before: picker source chips: one pressed-state chip per provider group above the list (All / Unsloth Studio / CheaperInference / OpenRouter) filters the rows to that source; derived from the same rowGroup data as the headings, no routing rule changed (web suite 1637 green); then as before: PR 412 r1: provider now read from the API's CatalogModel.provider stamp (review F1: openai/cheaperinference/<id> parsed as OpenAI); unstamped rows read 'Platform key'; then as before: PR 412: launcher picker and route labels name the provider, not the gateway -- rows grouped self-hosted / own keys / provider catalogs with counted headings; platformRouteLabel, byokRouteLabel and catalogModelProvider added to harness-routing.ts; no admission or routing rule changed (web suite 1631 green); then as before: attested 2026-09-16: studio-load layer 2 added optional endpoints/onLoadStudioModel props to agent-selector.tsx and a pure studioLoadRefusal helper to harness-routing.ts; harness admission and routing rules are untouched; then as before: PR 398 r3: live self-hosted smoke sweep on Unsloth Studio (38 agents, one at a time) and the provider identity rule it corrected; then as before: self-hosted admission inherits a platform gateway proof of the same protocol (test_a_platform_gateway_proof_admits_self_hosted_aliases_for_that_harness; core, roster and CLI registry suites green); then as before: PR399 artifact-storage dependency wiring: API startup reuses the existing public store by default or builds one configured original-store adapter; artifact routes receive that adapter and preserve projected fallback on failed original probes. No harness/provider selector or explicit on-demand image policy changes. The 3,667-test affected gate passed before main integration, and both current-head API CI shards passed. Prior attestation: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: API dependency wiring gives imported-trial artifact and live-trajectory recovery a dedicated storage adapter with leased cache admission; current-main agent reasoning-effort selection and launch plumbing are preserved. Focused storage, stream, and startup checks pass; prior roster, BYO gateway, model-price, and catalog verification remains unchanged. Earlier (main): Ticket 461 (2026-09-22): `routers/settings.py` gained `GET`/`PUT /settings/spend-limit`, the caller's own per-run gateway cap (null clears it); no harness, provider or catalog rule changed. Read against `routers/settings.py` and `schemas.py` `SpendLimitRead`. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425: CheaperInference's provider row now serves the judge surface too, with its judge route reviewed as openai/cheaperinference/<slug> (proved live against the dev gateway); 423: harness-routing.ts's studioLoadRefusal no longer refuses an unloaded Studio target and gained studioLoadNotices/studioLoadNoticeText; the harness/model matrix this doc describes is unchanged.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 422 / PR 425 (rebased onto #423, 2026-09-17T13:07:04Z): a queued job whose dataset image is still publishing holds (pending_image_publish_*), the worker rechecks and defers or fails non-retryably on timeout/failed/incomplete; retries and frozen replacements inherit the hold via pending_publish_hold; api jobs/run_groups 354 and worker 95 green; then as before: ticket 424 / PR 423 (rebased onto #421 and #422, 2026-09-17T01:42:12Z): per-credential priced listings force the user's own key, fetch admission-fresh, prefer the direct provider row; the picker fetches once per credential, drops rows a fresh listing no longer names, disables an unavailable credential's route and blocks Launch on it in both the benchmark launcher and the task-page run form (credentialListingRefusal); web 961 passed, api credential-models 8 passed; then as before: ticket 421 (head 284c4684, 2026-09-16T23:37:46Z): the task and draft workbench 'Set up a run' form renders the shared AgentSelector for one target (maxTargets=1, a pick at the cap replaces the harness), the old model-first selects, bindDiscoveryOption and modelDiscoveryOptions are deleted, and an unloaded Studio pick blocks Run with a Settings pointer; six red-then-green RTL tests, agent-selector/workbench/run-setup/harness-routing/combobox suites 261 green, eslint and tsc clean; then as before: PR 419 restack on 413 (head 455ea5e5, 2026-09-16T22:23:12Z): the on-read endpoint re-probe rows (roster and judge routes re-probe stale public endpoints under one read deadline) carried over the merged picker note unchanged; then as before: PR 413 r15 (head 7eab3b33, 2026-09-16T22:15:30Z): the normative unstamped-row rule now states the platform-key default the r14 code applies (Codex P2, doc-only, no code change); then as before: PR 413 r14 (head 59b29071, 2026-09-16T22:02:04Z): an unstamped platform catalog row is filed under the platform key's provider in the source list, the route dropdown and the row filter (Codex P2, one red-then-green test; two tests updated to the new rule); agent-selector, combobox, model-search and harness-routing suites 205 green, eslint and tsc clean; then as before: PR 413 r12 (head e3a231c7, 2026-09-16T21:29:58Z): platform provider sources derive from the roster, the live catalog is owned by the transport, the searching note is scoped, a live-only id is never a platform pick (Codex P1 x3, P2 x2); full web suite 1675 green; then as before: PR 413 r11 (head 6b1986e6, 2026-09-16T21:02:15Z): unavailable sources are omitted from the route dropdown, only the run's current route stays disabled with its reason (Dave: only present when available); full web suite 1658 green; then as before: PR 413 r10 (head 325dac1f, 2026-09-16T20:58:48Z): self-hosted entries move every ordered target and judge peers; BYOK sources derive from modelRoutes; an unavailable current pick is not reused; duplicate BYOK labels carry an id tail (Codex P1 x3, P2 x2); full web suite 1658 green; then as before: PR 413 r9 (head 5a02c857, 2026-09-16T20:47:06Z): writer self-review of the route/source matrix; the direct source is created from the agent's credential as well as its rows, so an empty native catalog no longer exposes platform rows under the native credential; full web suite 1654 green; then as before: PR 413 r8 (head 2592dda5, 2026-09-16T20:41:03Z): the direct picker source is derived from the roster's native catalog so a live outage empties rather than drops it; the fallback selects filter by the chosen route source (Codex P1/P2); full web suite 1653 green; then as before: PR 413 r7 (head 1cf8ea35, 2026-09-16T20:30:07Z): self-hosted route entries disabled with their probe reason when nothing is selectable; the picker's active row is keyed by source (Codex P2 x2); full web suite 1651 green; then as before: PR 413 r6 (head cd379fe3, 2026-09-16T20:16:48Z): the live-error and stale-catalog status notes are gated on the active OpenRouter source like the outage banner (Codex P2); picker suites 137 green; then as before: PR 413 r5 (head 881a95bc, 2026-09-16T20:08:57Z): the caller's own credential is a picker source distinct from the platform key (a platform-only row never shows under the native credential), duplicate self-hosted labels carry the endpoint id tail; full web suite 1648 green; then as before: PR 413 r4 (head 07d2c6c2, 2026-09-16T19:56:02Z): Codex round 3 fixed with a red-then-green test each: live OpenRouter picks keep their route, a provider entry moves every ordered target to its own model and is disabled when a peer cannot run it or it has no selectable model, the OpenRouter outage banner is scoped to the OpenRouter source; full web suite 1646 green; then as before: PR 413 r3 (head b6e5e24f, 2026-09-16T19:41:34Z): chips replaced by the route dropdown per Dave ('just add to this'): one entry per platform provider and per self-hosted server beside the caller's keys, no Platform LiteLLM entry; choosing one moves the target and filters the picker through a source prop; route block above the model list; full web suite 1641 passed, type-check and lint clean; then as before: PR 413 r2 (head 74ed5e27, 2026-09-16T19:22:10Z): full web suite 1641 passed after the review fixes (source chips survive a no-match query, Show more gated to the live source, duplicate-label tails, source-aware status count, roving toolbar focus); evidence recorded after the fixes, per Codex P1; then as before: picker source chips: one pressed-state chip per provider group above the list (All / Unsloth Studio / CheaperInference / OpenRouter) filters the rows to that source; derived from the same rowGroup data as the headings, no routing rule changed (web suite 1637 green); then as before: PR 412 r1: provider now read from the API's CatalogModel.provider stamp (review F1: openai/cheaperinference/<id> parsed as OpenAI); unstamped rows read 'Platform key'; then as before: PR 412: launcher picker and route labels name the provider, not the gateway -- rows grouped self-hosted / own keys / provider catalogs with counted headings; platformRouteLabel, byokRouteLabel and catalogModelProvider added to harness-routing.ts; no admission or routing rule changed (web suite 1631 green); then as before: attested 2026-09-16: studio-load layer 2 added optional endpoints/onLoadStudioModel props to agent-selector.tsx and a pure studioLoadRefusal helper to harness-routing.ts; harness admission and routing rules are untouched; then as before: PR 398 r3: live self-hosted smoke sweep on Unsloth Studio (38 agents, one at a time) and the provider identity rule it corrected; then as before: self-hosted admission inherits a platform gateway proof of the same protocol (test_a_platform_gateway_proof_admits_self_hosted_aliases_for_that_harness; core, roster and CLI registry suites green); then as before: PR399 artifact-storage dependency wiring: API startup reuses the existing public store by default or builds one configured original-store adapter; artifact routes receive that adapter and preserve projected fallback on failed original probes. No harness/provider selector or explicit on-demand image policy changes. The 3,667-test affected gate passed before main integration, and both current-head API CI shards passed. Prior attestation: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: codex catalog layer restacked on PR 388 (stack rebased onto main); then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: API dependency wiring gives imported-trial artifact and live-trajectory recovery a dedicated storage adapter with leased cache admission; current-main agent reasoning-effort selection and launch plumbing are preserved. Focused storage, stream, and startup checks pass; prior roster, BYO gateway, model-price, and catalog verification remains unchanged."
  status: pass
stale_after: "2027-03-07"
related:
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/architectures/self-hosted-model-relay.md"
  - "okf/schemas/agent-roster.md"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "okf/research/acceptance-trials.md"
depends_on:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
implements:
  - "okf/adrs/adr-0003-provider-neutral-model-gateway.md"
supersedes:
  - "docs/harbor-harness-provider-matrix.md"
covers:
  - "services/api/src/ge_api/adapters/harbor_roster.py"
  - "web/src/lib/harness-routing.ts"
  - "packages/ge-core/src/ge_core/harbor/harness_registry.py"
  - "packages/ge-core/src/ge_core/harbor/provider_support.py"
  - "packages/ge-core/src/ge_core/harbor/pin.py"
  - "packages/ge-core/src/ge_core/models/agent_roster.py"
  - "services/api/src/ge_api/routers/agents.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/services/agents.py"
  - "web/src/components/agent-selector.tsx"
  - "web/src/components/harness-version-picker.tsx"
  - "web/src/components/openrouter-model-combobox.tsx"
  - "packages/ge-core/src/ge_core/adapters/provider_http_catalogs.py"
  - "packages/ge-core/src/ge_core/adapters/model_catalogs.py"
  - "packages/ge-core/src/ge_core/models/model_providers.py"
  - "packages/ge-core/src/ge_core/models/model_shapes.py"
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
Fourteen retained real-run records bind all twelve policies to their current
source hashes. The runner image contract covers the complete declared source
closure. Harbor still owns execution and environments; GUI select-to-results
acceptance remains a separate gate.

## Implemented contract (source checked 2026-09-05)

Harbor's installed factory, pinned revision, provider declarations, and retained
smoke ledger determine available routes. The registry in `harness_registry.py`
binds its snapshot to those inputs. A handwritten harness count or table copied
from an older Harbor release is not current admission authority.

The registry distinguishes a source-supported route from retained runtime proof
and from an explicit blocker. Credential delivery channels and wire protocols
are separate facts: OpenAI-compatible, Anthropic-compatible, and Responses
transport cannot be inferred from a harness's native subscription login.
The API roster and agent selector consume the registry contract.
The API `agents.py` service combines credential health, provider compatibility,
retained gateway proof, and model availability into each caller's roster.
The Harbor roster adapter derives native definitions and credential/provider
compatibility from the pinned runtime. The frontend `harness-routing.ts` helper
uses the served roster and catalog freshness to determine offered models and
(488) does not refuse a target whose credential row simply cannot list, since
`credential_models_catalog` answers `listing_unsupported` for it, matches a listed
model by provider id or Harbor name (a native target stores the provider's own id), and
native, platform-gateway, or self-hosted route selection.
When the vault holds more than one usable credential for the agent's provider
and kinds, the launch form's route select lists each one (the same
`GET /credentials` rows the judge picker reads) and the chosen `credential_id`
travels on the launch; with no list it falls back to the server's preferred
credential (PR 346).

**460:** DeepSeek is the second `LITELLM_BYOK` row (`ModelProvider` in
`model_providers.py`). A stored DeepSeek key adds a `byo_api_key` route exactly
as CheaperInference's does, under the same `GE_CHEAPERINFERENCE_BYOK_ENABLED`
switch, with the same OpenAI-compatible Harbor channel and no new credential
channel; its models are `deepseek/<model>`. DeepSeek is run-surface only; the
judge dropdown does not offer it.

CheaperInference adds a credential-bound `byo_api_key` route without adding a
new Harbor credential channel. The API advertises the provider only while the
rollout switch is enabled, validates its catalog with the selected vault key,
and returns route catalogs keyed by credential identity. The selector preserves
that identity from model discovery through every compatible harness; Harbor
receives only the job-scoped LiteLLM key.

The API `model_catalogs.py` service supplies both agent and judge catalogs. It
selects runnable credentials by provider and skips live CLI enumeration when the
caller lacks a runnable subscription credential. After provider I/O, it rechecks
API-key credential health and removes catalog models if the credential was revoked.
A caller that serves a row from elsewhere passes it in `exclude`, and that row is
never fetched: the judge picker excludes gateway-billed judges, which list the
synced platform rows instead (ticket 441).

API dependency wiring separates cold imported-trial artifact recovery from the
primary object-storage adapter. Both point at the configured CAS, while their
independent materialization semaphores keep trace browsing from occupying the
slots used by task preparation and authoring.

**Direct-API-key catalogs (ticket 191), extended to OAuth (ticket 192).**
Three provider rows enumerate live over HTTP rather than a local CLI probe:
`claude-code` (`GET api.anthropic.com/v1/models`), `openai` (`GET
api.openai.com/v1/models`, feeds `qwen-coder`), and `google` (`GET
generativelanguage.googleapis.com/v1beta/models`, feeds `gemini-cli`).
`claude-code` no longer reads the local `claude /model` CLI: its catalog
resolves a runnable Anthropic credential independent of the credential the run
itself launches with -- an API key when the caller holds one (`x-api-key`),
otherwise (192) the caller's own OAuth subscription credential (`Authorization:
Bearer` plus `anthropic-beta: oauth-2025-04-20`), so an Anthropic API key is no
longer required anywhere in the path. `AnthropicModelsCatalog.SUPPORTS_OAUTH`
is the opt-in flag; `openai` and `google` have not reviewed the header shape
and still refuse a non-API-key credential with `platform_key_missing`. `openai`/
`google` are new `access_mode=API_KEY` rows with no `harness`, so the roster's
credential-path fallback (previously `settings.credential_model_catalogs`,
now empty by default) resolves them by `(credential_provider, kind)` instead.
Each source is TTL-cached (`GE_API_CATALOG_REFRESH_DAYS`, default 7) in
`ge_core.adapters.provider_http_catalogs`, with a `POST
/settings/credentials/catalogs/refresh` action to clear the cache early. The same
router serves `GET`/`PUT /settings/spend-limit`, the caller's own per-run gateway cap
(461), which touches no harness or catalog rule. A
provider with neither a platform key nor a caller credential returns an empty
catalog with `reason=platform_key_missing` (a supplied-but-unusable credential
stays `credential_unusable`), rendered by `harness-routing.ts`'s
`catalogUnavailableReasonLabel`. The refresh action is admin-only.

The [retained route matrix](../research/harbor-gateway-route-matrix.md) and
[gateway proof ledger](../research/gateway-smokes.json) contain dated evidence.
They do not prove an untested model, a changed harness revision, or a different
execution lane works. Refresh/proof commands are explicit operations; this
follow-up uses explicit local canaries against free gateway models, with outcomes
retained separately from historical records.

## Bounded OpenRouter roster and combobox (ticket 169)

OpenRouter's full catalog is too large to embed in every roster response, so
the API serves it as a bounded, searchable page instead: `single_provider_catalog`
(`services/api/src/ge_api/services/model_catalogs.py`) fetches one caller's
OpenRouter catalog on demand, and the router applies `rank_and_filter_models`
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

## Historical proof and self-hosted routing

The following records retain their original dates and limitations. Consult the
current registry for admission rather than treating this prose as a live roster.

## Self-Hosted Route (ticket 144, ADR-0006)

A second gateway route. Since 2026-09-15 (principal ruling) a harness that
holds a retained platform-gateway proof at the current pin is admitted for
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
aliases `sh-<endpoint8hex>-<slug>-<8hex>`, where the trailing digest is
`sha256(model_id)[:8]` and is present whenever the slug differs from the
model id; the alias shape sidesteps Codex's model-name truncation. `ge registry smoke-gateway --harness <name> --model
sh-…` retains a proof with `provider = "self-hosted"`, which sets
`routing.self_hosted_smoke_proven` on the roster row; any connected alias of
the caller is then admitted for that harness through
`HarnessRegistryView.self_hosted_plan`.

| Harness | Protocol through the gateway | Self-hosted proof |
|---------|------------------------------|-------------------|
| goose | OpenAI-compatible | retained 2026-09-02: ace-diy task 4 on `sh-695e164a-qwen-qwen3.8-27b-401f` (recorded under the 4-hex digest then in force; the same model resolves to `…-401ffb2c` today), three runs (`912ffa89…` 0.375, `c8d13f4e…` 0.625, `e1230fb4…` 0.875), judge through the same alias, jobs recorded with dates |
| claude-code | Anthropic-compatible (`/v1/messages`, translated by LiteLLM) | not yet retained |
| codex | OpenAI Responses (`/v1/responses`) with the slash-free alias | not yet retained |
| qwen-coder, aider, trae-agent, pi | OpenAI-compatible | not yet retained |

Until a proof is retained the roster offers no self-hosted alias for that
harness and the settings page says so; the launcher disables the harness
with its reason.

## Model selection feedback

The model picker keeps a separate **Selected model** summary with the full model
name and ID. A live-only selection retains its last known display name while
other result pages load; current catalog names refresh it. The name cache resets
when the caller, harness, or selected ID changes and never supplies routing or
availability facts. Disabled options announce their effective catalog refusal
reason as well as rendering it visually. The selected result carries a checkmark and selected label; hovering
or moving keyboard focus uses a neutral highlight and does not change the target
until click or Enter. Search and Free only filter the results, while the summary
continues to show the actual target, including a paid target hidden by Free only.
Unavailable harness names stay compact in the native dropdown; the adjacent
**Harness compatibility** disclosure retains the server's full refusal and route
facts. These display changes do not change launch admission or credential routing.

Model route labels use the roster provider name. Unpriced native API-key models
say **metered by the provider**; other unpriced options say **pricing unavailable**
rather than assuming a subscription. A usable alternate route suppresses a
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
proof is exact to the pinned Harbor source and model; changing the pin requires
new proofs. Historical ledger rows remain readable using their original mapping,
so a changed model prefix cannot invalidate every other row. Only proofs matching
the current pin can enable routes. This canary
checks integration, not general benchmark quality or every model's capability.

No database migration is introduced. Deployment requires the updated Python
lockfile, API/worker services, and a rebuilt Batch runner image. A local image
build does not constitute a cloud rollout.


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
and degrades to the fresh OpenRouter catalog or the retained smoke model; it
does not make the roster endpoint unavailable.

## Launch options projected from Harbor declarations — 2026-09-14 (layer 1)

Each pinned Harbor agent declares its tunables as `CLI_FLAGS` / `ENV_VARS`
descriptors (`kwarg`, `type` in str/int/bool/enum, `choices`, `default`).
`ge_core.harbor.launch_options` projects them into `LaunchOption` rows per
harness and applies one policy: enum, bool and int options are user-facing by
default; free strings are not unless the provider row binds them to a catalog
field; command, path, package, permission and cost-limit names are denied until
reviewed (`LAUNCH_OPTION_POLICY.denied_names`). The provider row's
`catalog_option_bindings` (codex: `reasoning_effort → efforts`) turns a bound
option into an enum over `effort_values`, and a picked catalog model narrows it
further at admission. `admit_launch_options` coerces values by kind and refuses
anything undeclared, denied, mistyped or outside the model's tiers; the local
runner admits `agents[].kwargs` through it before Harbor sees them, so a Harbor
pin bump surfaces a new flag with no edit outside the policy table. Layer 2
publishes the options on the roster and accepts them at submission; layer 3
renders them generically and retires `model_effort`.

## Provider-named routes in the launcher — 2026-09-16 (PR 412)

The picker and both route dropdowns stop saying "Platform LiteLLM": LiteLLM is
orchestration, so a route reads `<Provider> · platform key`
(`platformRouteLabel`), `<Provider> · <credential label>` (`byokRouteLabel`) or
the self-hosted server's kind and endpoint label (`selfHostedSourceLabel`). The
provider is the `provider` field the API stamps on every gateway catalog row
from `PLATFORM_GATEWAY_PROVIDERS` (`CatalogModel.provider`; review found
`openai/cheaperinference/<id>` read as OpenAI when parsed from the Harbor
name), so a new platform provider or server kind needs no picker edit. A
gateway row without a stamp (a choices-only catalog, the retained smoke model)
is filed under `PLATFORM_KEY_PROVIDER = "openrouter"`, the platform key's own
provider that `gatewayModelId` already strips from the smoke model, so the
platform-key source never hides it (Codex, PR 413 r14); direct and self-hosted
rows are never given a guessed provider. Picker rows are stable-sorted into groups with counted
headings -- the caller's self-hosted servers, then their own keys, then provider
catalogs -- while keyboard indices stay global. Admission and routing rules on
this page are untouched.

Source selection (2026-09-16 follow-on, PR 413): the Credential / route dropdown lists every source -- native credentials, the caller's own gateway keys, one entry per platform provider ("OpenRouter · platform key", "CheaperInference · platform key") and one per self-hosted server ("Unsloth Studio · <endpoint>"); LiteLLM is never named. Choosing an entry moves the target onto that source and the picker shows only that source's rows; the dropdown sits above the model list. An unavailable source is not offered; only the run's current route stays listed, disabled with its reason (Dave, 2026-09-16). Admission and routing rules are untouched.

## Harness versions — 2026-09-23

Harbor's installed agents take a `version` constructor kwarg reached through `agents[].kwargs`; it is not a documented job-config field. Of the npm-installed harnesses GE runs, `claude-code`, `codex` and `gemini-cli` install exactly the requested release, while `antigravity-cli`, `aider` and `cursor-cli` ignore it. [Harness release catalog](harness-release-catalog.md) owns which harnesses accept a pick and the synced release table. Routing and admission on this page are unchanged.

In the benchmark launcher, `agent-selector.tsx` shows `HarnessVersionPicker` on each card whose roster entry carries `harness_versions`; the prop `pickHarnessVersions` is off elsewhere, because the task and draft run path does not forward a pick. Its first option, `Newest (<version>, frozen at launch)`, sends no pick; the list shows the roster window and the last sync time, and an empty window says the run installs the newest release. Such a harness may be added a second time through the existing add-harness control, which copies the card without its pick, but only while it has fewer cards than listed releases; otherwise it keeps the "already selected" refusal. Route and model changes rebuild the targets, and `carryHarnessVersions` keeps each card's pick across a rebuild that keeps the card count; an add or remove shifts the cards, so nothing is carried.
