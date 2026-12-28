import type {
  AgentCatalogModel,
  AgentModelRoute,
  AgentRosterEntry,
  AgentVerdict,
  CatalogUnavailableReason,
  CredentialKind,
  CredentialProvider,
  CredentialSource,
  ModelEndpoint,
  RunTargetSelection,
  UnreadableAgent,
} from "@/contracts";
import type { AgentCatalogEntry } from "@/data/agent-catalog-client";
import type { CredentialModelListing } from "@/data/client";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { cardRow } from "@/lib/harness-versions";
import { findStudioLoadModel, isSelfHostedAlias } from "@/lib/self-hosted";

/** The provider the owner's own key serves: the retained smoke model is
 *  registered as `openrouter/<id>` (PLATFORM_GATEWAY_PROVIDERS default). */
export const OWNER_KEYS_PROVIDER: CredentialProvider = "openrouter";

// The server's list of self-hosted aliases is the admission decision; nothing
// here re-derives it from `routing`.

/** The caller's self-hosted catalog is usable while the API still serves it:
 *  a heartbeat-live relay stays runnable for the API's stale window. */
export function selfHostedCatalogFresh(
  agent: AgentRosterEntry | undefined,
): boolean {
  const catalog = agent?.selfHostedModels;
  return Boolean(catalog && catalog.freshness !== "unavailable");
}

export function agentOffersSelfHostedModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): boolean {
  return Boolean(
    agent &&
    agent.state === "available" &&
    providerModelId &&
    isSelfHostedAlias(providerModelId) &&
    selfHostedCatalogFresh(agent) &&
    agent.selfHostedModels?.choices.includes(providerModelId),
  );
}

/** The server's `gateway_selection_id`: the owner-keys provider's Harbor name goes bare, others stay whole. */
function gatewaySelectionIdOf(model: string): string {
  const prefix = `${OWNER_KEYS_PROVIDER}/`;
  return model.startsWith(prefix) ? model.slice(prefix.length) : model;
}

/** A roster choice may use either the provider id or its Harbor name. */
export function catalogModelMatchesId(model: AgentCatalogModel, id: string): boolean {
  return model.providerModelId === id || model.harborModelName === id;
}

/** A stored listing predating this roster observation cannot replace it. */
export function currentListing(route: AgentModelRoute, listing?: CredentialModelListing) {
  return listing && !listing.liveAccountCatalog && rosterReadAfter(route.catalog.observedAt, listing)
    ? undefined : listing;
}

/** Project one key on one harness release. A Harbor name always owns its literal, even when disabled. */
export function ownKeyModels(
  agent: AgentRosterEntry,
  route: AgentModelRoute,
  items: readonly AgentCatalogModel[],
) {
  const offered = new Set<string>();
  for (const sibling of agent.modelRoutes ?? []) {
    if (sibling.credentialId !== route.credentialId) continue;
    for (const id of sibling.catalog.choices) offered.add(id);
    // Embedded rows already carry selection IDs, including disabled rows omitted from choices.
    for (const model of sibling.catalog.models ?? []) offered.add(model.providerModelId);
  }
  // When a provider repeats an ID, admit_own_key_price checks the first row, even if disabled.
  const exact = new Map<string, AgentCatalogModel>();
  for (const item of items) {
    if (!exact.has(item.harborModelName)) exact.set(item.harborModelName, item);
  }
  const alternates = new Map<string, string | null>();
  for (const [name, item] of exact) {
    const id = item.gatewaySelectionId ?? item.providerModelId;
    // gateway_selection_id admits bare OpenRouter IDs independently of the platform owner's provider.
    if (exact.has(id) || (!offered.has(id) && route.provider !== "openrouter")) continue;
    alternates.set(id, alternates.has(id) ? null : name);
  }
  const models: AgentCatalogModel[] = [];
  const byId = new Map<string, AgentCatalogModel>();
  for (const [name, item] of exact) {
    const id = item.gatewaySelectionId ?? item.providerModelId;
    const accepted = alternates.get(id) === name;
    const preferred = accepted && offered.has(id) ? id : name;
    const alternate = accepted && preferred !== id ? id : undefined;
    const model = item.providerModelId === preferred && item.gatewaySelectionId === alternate
      ? item
      : { ...item, providerModelId: preferred, gatewaySelectionId: alternate };
    models.push(model);
    byId.set(name, model);
    if (accepted) byId.set(id, model);
  }
  return { models, byId };
}

/** The selected row on this credential, including its supported off-page selection ID. */
export function ownKeyCatalogModel(route: AgentModelRoute, id: string) {
  const models = route.catalog.models;
  const exact = models?.find((model) => model.harborModelName === id);
  if (exact) return exact;
  let match: AgentCatalogModel | undefined;
  for (const model of models ?? []) {
    if (model.providerModelId !== id && model.gatewaySelectionId !== id) continue;
    if (match && match.harborModelName !== model.harborModelName) return undefined;
    match ??= model;
  }
  return match;
}

/** The roster with each BYOK route's catalog replaced by its credential's
 *  live listing (ticket 424, Codex r6): a fresh listing is the account's
 *  whole catalog and an unavailable one its verdict, so every route check,
 *  target validation and default sees them; a stale listing leaves the
 *  roster snapshot in place. */
export function rosterWithListings(
  roster: readonly AgentRosterEntry[],
  listings: ReadonlyMap<string, CredentialModelListing>,
): readonly AgentRosterEntry[] {
  if (listings.size === 0) return roster;
  return roster.map((agent) => {
    if (!agent.modelRoutes) return agent;
    let changed = false;
    const modelRoutes = agent.modelRoutes.map((route) => {
      if (!isByokRoute(route)) return route;
      const listing = currentListing(route, listings.get(route.credentialId));
      if (listing?.freshness !== "fresh" && listing?.freshness !== "unavailable") return route;
      changed = true;
      if (listing.freshness === "unavailable") {
        return {
          ...route,
          catalog: {
            ...route.catalog,
            freshness: "unavailable" as const,
            ...(listing.reason ? { reason: listing.reason } : {}),
            choices: [],
            models: [],
          },
        };
      }
      const { models } = ownKeyModels(agent, route, listing.items);
      return {
        ...route,
        catalog: {
          ...route.catalog,
          reason: listing.reason,
          freshness: "fresh" as const,
          // The listing is the whole list, so the card's cut flag no longer holds (STA-872).
          truncated: false,
          choices: models.filter((model) => model.available).map((model) => model.providerModelId),
          models,
          // Keep the route's observedAt when the roster saw it later, so rosterObservedAt still sees that read (T14b).
          ...(rosterReadAfter(route.catalog.observedAt, listing) || !listing.observedAt
            ? {}
            : { observedAt: listing.observedAt }),
          ...(listing.freshUntil ? { freshUntil: listing.freshUntil } : {}),
          ...(listing.staleUntil ? { staleUntil: listing.staleUntil } : {}),
        },
      };
    });
    return changed ? { ...agent, modelRoutes } : agent;
  });
}

/** Each own key the targets' stored card rows list whole (fresh, every model, STA-872) as its
 *  listing; a key a REST-read row names (no listing event re-reads it) or an id-only route names is left out. */
export function storedListings(
  rows: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): ReadonlyMap<string, CredentialModelListing> {
  const listings = new Map<string, CredentialModelListing>();
  const partial = new Set<string>();
  for (const target of targets) {
    const row = cardRow(rows, target);
    for (const route of row?.modelRoutes ?? []) {
      if (!isByokRoute(route)) continue;
      const { catalog } = route;
      const read = row?.clientReadSequence !== undefined;
      if (read || catalog.freshness !== "fresh" || catalog.truncated || !catalog.models?.length) {
        partial.add(route.credentialId);
        continue;
      }
      // The API stores only a list with no deadline, so it changes only with a rebuilt card.
      listings.set(route.credentialId, {
        items: catalog.models,
        total: catalog.models.length,
        freshness: "fresh",
        ...(catalog.reason ? { reason: catalog.reason } : {}),
        ...(catalog.observedAt ? { observedAt: catalog.observedAt } : {}),
      });
    }
  }
  for (const id of partial) listings.delete(id);
  return listings;
}

/** True when the roster observed a credential's models at `seen`, after a fresh
 *  `listing` did, so the roster read is the later word. */
export function rosterReadAfter(
  seen: string | undefined,
  listing: CredentialModelListing,
): boolean {
  // Review (PR 2594): stored retry success clears failures through a listings event;
  // live failures without timestamps use page settlement order in the picker.
  if (listing.freshness !== "fresh" || !seen || !listing.observedAt) return false;
  return Date.parse(seen) > Date.parse(listing.observedAt);
}

/** When the roster last observed this credential's models, over every route that runs
 *  on it; undefined when none of its routes carries an observation. */
export function rosterObservedAt(
  roster: Iterable<AgentRosterEntry>,
  credentialId: string,
): string | undefined {
  let latest: string | undefined;
  for (const agent of roster) {
    for (const route of agent.modelRoutes ?? []) {
      const seen = route.catalog.observedAt;
      if (route.credentialId !== credentialId || !seen) continue;
      if (!latest || Date.parse(seen) > Date.parse(latest)) latest = seen;
    }
  }
  return latest;
}

/** A selected BYOK target whose credential's own listing came back
 *  unavailable cannot launch (ticket 424, Codex r2): the listing is the
 *  live verdict, the roster only a snapshot. */
export function credentialListingRefusal(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  listings: ReadonlyMap<string, CredentialModelListing>,
): string | null {
  for (const target of targets) {
    if (target.credentialSource !== "byo_api_key" || !target.credentialId) continue;
    const listing = listings.get(target.credentialId);
    if (!listing) continue;
    const row = cardRow(roster, target);
    const nativeCatalog =
      row?.credentialChoices?.find((choice) => choice.credentialId === target.credentialId)
        ?.modelCatalog ?? row?.modelCatalog;
    // A stored CLI list is read at the card's own release; the card row decides.
    if (!target.gateway && nativeCatalog?.userListed) continue;
    const route = row
      ?.modelRoutes?.find(
        (candidate) =>
          isByokRoute(candidate) &&
          candidate.credentialId === target.credentialId,
      );
    const label = route?.credentialLabel ?? `credential ${target.credentialId.slice(0, 8)}`;
    // A row that cannot list (488) is not a launch problem; the roster catalog decides.
    if (listing.freshness === "unavailable" && listing.reason === "listing_unsupported") continue;
    if (listing.freshness === "unavailable") {
      return `${label}: ${catalogUnavailableText(listing.reason, route?.provider)}`;
    }
    // A fresh listing is the whole account (Codex r3): the selected model
    // must still be in it and available.
    if (listing.freshness === "fresh" && target.providerModelId) {
      const id = target.providerModelId;
      if (target.gateway && route && !currentListing(route, listing)) continue;
      const listed = target.gateway && row && route
        ? ownKeyModels(row, route, listing.items).byId.get(id)
        : listing.items.find((model) => catalogModelMatchesId(model, id));
      if (!listed) {
        return `${label}: ${target.providerModelId} is no longer in this account's catalog`;
      }
      if (!listed.available) {
        return `${label}: ${target.providerModelId} is ${listed.availabilityReason ?? "unavailable"} on this account`;
      }
    }
  }
  return null;
}

export const STUDIO_RELOAD_REFUSAL =
  "A self-hosted model is reloading; wait for it to finish before launching.";

/** An unloaded Studio target no longer blocks launch (423); unresolved
 *  endpoints (PR 409 finding 3) and a manual load in flight still do. */
export function studioLoadRefusal(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  endpoints: readonly ModelEndpoint[] | undefined,
  activeLoads: ReadonlySet<string> = new Set(),
  endpointsError: Error | null = null,
): string | null {
  const selfHostedTargets = targets.filter((target) => {
    const agent = cardRow(roster, target);
    return agentOffersSelfHostedModel(agent, target.providerModelId);
  });
  if (selfHostedTargets.length === 0) return null;
  if (endpoints === undefined) {
    return endpointsError
      ? `Self-hosted model state could not be loaded (${endpointsError.message}); retry from Settings → Endpoints.`
      : "Checking self-hosted model state…";
  }
  if (
    selfHostedTargets.some(
      (target) => target.providerModelId != null && activeLoads.has(target.providerModelId),
    )
  ) {
    return STUDIO_RELOAD_REFUSAL;
  }
  return null;
}

/** The pending sampling forms (form id to model alias) after one form reports. */
export function withSamplingPending(
  current: ReadonlyMap<string, string>,
  formId: string,
  gatewayAlias: string,
  pending: boolean,
): ReadonlyMap<string, string> {
  if (current.has(formId) === pending) return current;
  const next = new Map(current);
  if (pending) next.set(formId, gatewayAlias);
  else next.delete(formId);
  return next;
}

/** Why launch waits on a chosen model's sampling: a run records the saved values. */
export function samplingPendingRefusal(
  targets: readonly RunTargetSelection[],
  pending: ReadonlyMap<string, string>,
): string | null {
  const aliases = new Set(pending.values());
  return targets.some(
    (target) => target.providerModelId != null && aliases.has(target.providerModelId),
  )
    ? 'A self-hosted model\'s sampling has an unsaved edit: press "Save sampling" under that model, or undo the edit, before launching.'
    : null;
}

export interface StudioLoadNotice {
  readonly gatewayAlias: string;
  readonly modelLabel: string;
  readonly endpointLabel: string;
  /** The model that will be evicted on the same endpoint, if any. */
  readonly swapsOutLabel: string | null;
}

/** One entry per distinct unloaded Studio alias the worker will load (423),
 *  naming the loaded model it evicts; empty means launch needs no load.
 *  `judgeAlias` covers a self-hosted judge, which admission loads too (430). */
export function studioLoadNotices(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  endpoints: readonly ModelEndpoint[] | undefined,
  judgeAlias: string | null = null,
): readonly StudioLoadNotice[] {
  if (!endpoints) return [];
  const notices: StudioLoadNotice[] = [];
  const seen = new Set<string>();
  const aliases: (string | null | undefined)[] = targets
    .filter((target) => {
      const agent = cardRow(roster, target);
      return agentOffersSelfHostedModel(agent, target.providerModelId);
    })
    .map((target) => target.providerModelId);
  if (judgeAlias) aliases.push(judgeAlias);
  for (const alias of aliases) {
    const found = findStudioLoadModel(endpoints, alias ?? undefined);
    if (!found || found.model.loaded === true || seen.has(found.model.gatewayAlias)) {
      continue;
    }
    seen.add(found.model.gatewayAlias);
    const endpoint = endpoints.find((candidate) => candidate.id === found.endpointId);
    const swapped = endpoint?.models.find(
      (model) => model.loaded === true && model.gatewayAlias !== found.model.gatewayAlias,
    );
    notices.push({
      gatewayAlias: found.model.gatewayAlias,
      modelLabel: found.model.displayName || found.model.modelId,
      endpointLabel: endpoint?.label ?? "the endpoint",
      swapsOutLabel: swapped ? swapped.displayName || swapped.modelId : null,
    });
  }
  return notices;
}

/** One line per notice: what will load, and what it swaps out. */
export function studioLoadNoticeText(notice: StudioLoadNotice): string {
  return notice.swapsOutLabel
    ? `Launching will load ${notice.modelLabel} on ${notice.endpointLabel}, swapping out ${notice.swapsOutLabel}.`
    : `Launching will load ${notice.modelLabel} on ${notice.endpointLabel}.`;
}

/** True when the row's native list is a fresh stored list of the whole account, from any release;
 *  enough to default a card with no model, never to prove absence (PR 2688 r4). */
export function nativeListIsFresh(agent: AgentRosterEntry): boolean {
  return Boolean(agent.modelCatalog.userListed) && agent.modelCatalog.freshness === "fresh";
}

/** True when the row's native list is a fresh stored list of the whole account taken at its own
 *  release, so a model absent from it is not offered (ticket 169 §2, T14b, PR 2688 r1). */
export function nativeListIsWhole(agent: AgentRosterEntry): boolean {
  const catalog = agent.modelCatalog;
  if (!nativeListIsFresh(agent)) return false;
  const release =
    agent.listedVersion ?? agent.harnessVersions?.newestVersion ?? agent.harnessVersions?.versions[0];
  return catalog.listedRelease === undefined || catalog.listedRelease === release;
}

/** The first model the agent's native list offers, or undefined while a live list is not fresh. */
export function firstSelectableNativeModel(
  agent: AgentRosterEntry,
): string | undefined {
  const live = agent.modelCatalog.models;
  if (live) {
    if (agent.modelCatalog.freshness !== "fresh") return undefined;
    return live.find((model) => model.available)?.providerModelId;
  }
  return agent.modelCatalog.choices[0];
}

/** The model a card starts on from the native list: a sign-in's or key's first, and none from a
 *  proxy's list or the owner's, which are sorted by letter, so the person picks (2026-12-24). */
export function defaultNativeModel(agent: AgentRosterEntry): string | undefined {
  const proxied = agent.credentialChoices?.some(
    (choice) => choice.credentialId === agent.satisfyingCredentialId && choice.kind === "api_proxy",
  );
  if (proxied || agent.modelCatalog.state === "gateway_proven") return undefined;
  return firstSelectableNativeModel(agent);
}

/** True when the agent's native list offers `providerModelId` as available. */
export function agentOffersNativeModel(
  agent: AgentRosterEntry,
  providerModelId: string | undefined,
): boolean {
  if (!providerModelId) return false;
  return nativeCatalogOffers(agent, providerModelId);
}

export function agentOffersModel(
  agent: AgentRosterEntry,
  providerModelId: string,
  gateway?: "litellm",
  credentialId?: string,
): boolean {
  if (agent.state !== "available") return false;
  if (agentOffersByokModel(agent, providerModelId, credentialId)) return true;
  if (
    agentOffersGatewayModel(agent, providerModelId, gateway) &&
    (gateway === "litellm" || !agent?.satisfyingCredentialId)
  )
    return true;
  if (agentUsesGatewayRoute(agent, providerModelId, gateway, credentialId)) return true;
  return nativeCatalogOffers(agent, providerModelId);
}

/** Whether the agent's own (native) catalog lists this model, freshly when it has rows. */
export function nativeCatalogOffers(
  agent: AgentRosterEntry,
  providerModelId: string,
): boolean {
  const models = agent.modelCatalog.models;
  if (models) {
    return (
      agent.modelCatalog.freshness === "fresh" &&
      models.some(
        (model) => model.providerModelId === providerModelId && model.available,
      )
    );
  }
  return agent.modelCatalog.choices.includes(providerModelId);
}

/** Whether the roster's choice list caps this provider's rows: a usable row of a
 *  capped provider is offered only when listed (PR 379 r5); other providers are not capped. */
export function credentialChoicesCap(
  agent: AgentRosterEntry,
  provider: CredentialProvider,
): boolean {
  return (agent.credentialChoices ?? []).some(
    (choice) => (choice.provider ?? agent.credentialProvider) === provider,
  );
}

/** The row as a team seat reads it: a seat names its login, so it also takes the proxies a launch admits by name. */
export function withNamedProxies(agent: AgentRosterEntry): AgentRosterEntry {
  if (!agent.namedProxies) return agent;
  // One of them can run it, whatever login the harness is short of elsewhere.
  return { ...agent, state: "available", reason: undefined, namedProxies: undefined,
    credentialChoices: [...(agent.credentialChoices ?? []), ...agent.namedProxies] };
}

/** The agent as one picked credential sees it: that choice's catalog becomes the
 *  native catalog, so every model and route check follows the pick (PR 379). */
export function agentForCredential(
  agent: AgentRosterEntry,
  credentialId: string | undefined,
): AgentRosterEntry {
  const choice = credentialId
    ? agent.credentialChoices?.find((c) => c.credentialId === credentialId)
    : undefined;
  if (!choice) return agent;
  const otherProvider =
    choice.provider !== undefined && choice.provider !== agent.credentialProvider;
  return {
    ...agent,
    ...(otherProvider
      ? { credentialProvider: choice.provider, credentialKinds: [choice.kind] }
      : {}),
    modelCatalog: choice.modelCatalog,
    satisfyingCredentialId: choice.credentialId,
    satisfyingCredentialSource: choice.source,
  };
}

/** Whether the pick's own key offers it. A cut card list cannot say no (STA-872), unless
 *  `listedOnly` asks what the list itself names, as moving a pick onto the key does. */
export function agentOffersByokModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  credentialId: string | undefined,
  { listedOnly = false }: { listedOnly?: boolean } = {},
): boolean {
  if (!agent || !providerModelId || !credentialId || agent.state !== "available") {
    return false;
  }
  const route = (agent.modelRoutes ?? []).find(
    (candidate) =>
      isByokRoute(candidate) &&
      candidate.credentialId === credentialId &&
      candidate.catalog.freshness !== "unavailable",
  );
  // Review (a cut list lets any id through, past a "delisted" lookup too), intended: it proves no
  // absence. Launch re-reads the key's whole list and refuses a model it lacks (`admit_own_key_price`).
  return route !== undefined &&
    (namedRouteListsModel(route, providerModelId) || (!listedOnly && ownKeyListCannotSay(route, providerModelId)));
}

/** True when Run refuses a keyless platform-gateway pick because no gateway list offers it, by
 *  the rule runTargetRefusal applies; a pick past a cut-short page is admitted (PR 2707 r1). */
export function gatewayPickNotOffered(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  gateway: "litellm" | undefined,
  credentialId: string | undefined,
): boolean {
  // The roster's own key on no own-key route is its fill, not a key the user picked (PR 2707 Hstw).
  const filled = credentialId === agent?.satisfyingCredentialId &&
    !(agent?.modelRoutes ?? []).some((route) => isByokRoute(route) && route.credentialId === credentialId);
  if (!agent || !providerModelId || gateway !== "litellm" || (credentialId && !filled) || agent.state !== "available") {
    return false;
  }
  // A cut page proves no absence, and a model an own-key route lists is asked a key for (PR 2707 r4, IvA0).
  const whole = gatewayListLoaded(agent) && agent.gatewayModels?.truncated !== true;
  return whole && !agentUsesGatewayRoute(agent, providerModelId, gateway) &&
    !byokModelProvider(agent, providerModelId);
}

/** True when the gateway list was read: the server's smoke-only fallback carries no freshness,
 *  and neither it nor an unreadable list proves a model absent (PR 2707 r2). */
export function gatewayListLoaded(agent: AgentRosterEntry): boolean {
  const freshness = agent.gatewayModels?.freshness;
  return freshness !== undefined && freshness !== "unavailable";
}

/** True when an own-key route was never read: no freshness, no models and no choices. */
export function ownKeyRouteUnread(route: NonNullable<AgentRosterEntry["modelRoutes"]>[number]): boolean {
  return route.catalog.freshness === undefined && !route.catalog.models?.length && route.catalog.choices.length === 0;
}

/** A cut list proves no absence; a Studio alias is never a key's model, whatever the list holds. */
function ownKeyListCannotSay(route: NonNullable<AgentRosterEntry["modelRoutes"]>[number], id: string): boolean {
  return route.catalog.truncated === true && !isSelfHostedAlias(id);
}

/** True when the own-key route on `credentialId` read its catalog and lacks the model;
 *  an unreadable, unread or partial catalog proves no absence (PR 2688 r5, STA-866, STA-872). */
export function ownKeyRouteLacksModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  credentialId: string | undefined,
): boolean {
  if (!agent || !providerModelId || !credentialId) return false;
  // Review finding declined (PR 2700 follow-up): no `state` guard is needed, because an
  // unavailable row lists no key route or only an unreadable one (PR 2700 r3, r5), which this
  // already reads as no proof.
  const route = (agent.modelRoutes ?? []).find(
    (candidate) => isByokRoute(candidate) && candidate.credentialId === credentialId,
  );
  return (
    route !== undefined &&
    route.catalog.freshness !== "unavailable" &&
    !ownKeyRouteUnread(route) &&
    !ownKeyListCannotSay(route, providerModelId) &&
    !namedRouteListsModel(route, providerModelId)
  );
}

/** Off-page alternates belong to a named key only, never to keyless provider discovery. */
function namedRouteListsModel(route: AgentModelRoute, id: string): boolean {
  return route.catalog.freshness === "fresh" && route.catalog.models
    ? ownKeyCatalogModel(route, id)?.available === true
    // The list holds selection ids, so a named OpenRouter key also answers to the Harbor name.
    : routeListsModel(route, id) ||
        (route.provider === OWNER_KEYS_PROVIDER && routeListsModel(route, gatewaySelectionIdOf(id)));
}

/** Whether an own-key route's catalog lists this model as available. */
function routeListsModel(
  route: NonNullable<AgentRosterEntry["modelRoutes"]>[number],
  providerModelId: string,
): boolean {
  return route.catalog.models
    ? route.catalog.models.some(
        (model) => catalogModelMatchesId(model, providerModelId) && model.available,
      )
    : route.catalog.choices.includes(providerModelId);
}

/** The provider of the first own-key route offering this model, if any. */
export function byokModelProvider(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): CredentialProvider | undefined {
  if (!agent || !providerModelId || agent.state !== "available") return undefined;
  const route = (agent.modelRoutes ?? []).find(
    (route) =>
      isByokRoute(route) &&
      route.catalog.freshness !== "unavailable" &&
      routeListsModel(route, providerModelId),
  );
  return route?.provider;
}

/** Whether any own-key route of this agent offers the model. */
export function agentOffersAnyByokModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): boolean {
  return byokModelProvider(agent, providerModelId) !== undefined;
}

/** The roster embeds one page of the gateway list (`truncated`): a pick the
 *  picker marked `gateway` that the page has no row for is the server's to admit. */
export function agentOffersGatewayModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  gateway?: "litellm",
): boolean {
  if (!agent || !providerModelId || agent.state !== "available") return false;
  const catalog = agent.gatewayModels;
  if (!catalog || catalog.freshness === "unavailable") return false;
  const row = catalog.models?.find((model) => model.providerModelId === providerModelId);
  if (row) return row.available;
  if (!catalog.models && catalog.choices.includes(providerModelId)) return true;
  return gatewayPickPastPage(agent, providerModelId, gateway);
}

/** A `gateway`-marked pick only a cut-short page vouches for: it has no row in
 *  the page and no own-key route lists it. The launch gate confirms it upstream. */
export function gatewayPickPastPage(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  gateway?: "litellm",
): boolean {
  if (!agent || !providerModelId || gateway !== "litellm") return false;
  // A self-hosted alias is the endpoint list's to offer, never this page's.
  if (isSelfHostedAlias(providerModelId)) return false;
  const catalog = agent.gatewayModels;
  if (!catalog || catalog.freshness === "unavailable" || catalog.truncated !== true) return false;
  const listed = catalog.models
    ? catalog.models.some((model) => model.providerModelId === providerModelId)
    : catalog.choices.includes(providerModelId);
  // An own-key route's model is that route's to offer, never assumed here.
  return !listed && !agentOffersAnyByokModel(agent, providerModelId);
}

export function agentUsesOrderedRoute(
  agent?: AgentRosterEntry,
  target?: RunTargetSelection,
): boolean {
  // A key of another provider (OpenRouter beside a sign-in, STA-1482) brings its own provider and list.
  // A key of the row's provider keeps the row's list, which is there before the key's own is read.
  const onKey = agent && !target?.gateway ? agentForCredential(agent, target?.credentialId) : agent;
  const seen = onKey?.credentialProvider === agent?.credentialProvider ? agent : onKey;
  return Boolean(
    agentUsesGatewayRoute(
      agent,
      target?.providerModelId,
      target?.gateway,
      target?.credentialId,
    ) ||
    // A card with no model yet may still be joined: its route and model are picked next.
    (!target?.providerModelId && onKey && gatewayModelId(onKey) && !keysBesideSignIn(onKey)) ||
    (seen?.credentialProvider === "openrouter" && seen.modelCatalog.models),
  );
}

export function gatewayModelId(agent?: AgentRosterEntry): string | undefined {
  if (!agent?.routing.gatewaySmokeProven) return undefined;
  const smoke = agent.routing.gatewaySmokeModel;
  return smoke && gatewaySelectionIdOf(smoke);
}

export function agentUsesGatewayRoute(
  agent?: AgentRosterEntry,
  providerModelId?: string,
  gateway?: "litellm",
  credentialId?: string,
): boolean {
  if (gateway === "litellm" && agentOffersByokModel(agent, providerModelId, credentialId)) {
    return true;
  }
  // A native credential pick scopes the view: with it, a model the gateway
  // also offers stays native unless `gateway` says otherwise (Devin, PR 379 r8).
  if (agent && credentialId && gateway !== "litellm") {
    agent = agentForCredential(agent, credentialId);
  }
  // A self-hosted alias has no credential route to fall back to: picking one
  // is picking the platform gateway, whatever `gateway` says.
  if (agentOffersSelfHostedModel(agent, providerModelId)) return true;
  if (
    agentOffersGatewayModel(agent, providerModelId, gateway) &&
    (gateway === "litellm" || !agent?.satisfyingCredentialId)
  )
    return true;
  const model = gatewayModelId(agent);
  if (!agent || !model) return false;
  if (providerModelId !== undefined) return gateway === "litellm" && providerModelId === model;
  // A card with no model is the gateway's only when the person picked that route (2026-12-24).
  return gateway === "litellm";
}

/** True when the row's own pick is a sign-in and saved OpenRouter keys sit beside it (STA-1482). It reads
 *  the choices, so a row seen through one of them (`agentForCredential`) answers the same. A row that asks
 *  for a pick has none: an unmarked only sign-in still reads preferred beside two keys with no default. */
export function keysBesideSignIn(agent: AgentRosterEntry): boolean {
  if (agent.credentialChoiceRequired) return false;
  const choices = agent.credentialChoices ?? [];
  return choices.some((choice) =>
    choice.preferred && choice.kind === "oauth_subscription" && choice.provider !== OWNER_KEYS_PROVIDER) &&
    choices.some((choice) => choice.kind === "api_key" && choice.provider === OWNER_KEYS_PROVIDER);
}

/** The saved OpenRouter keys that run a named model the card's own sign-in does not (STA-1482).
 *  A sign-in's ids are bare or `xai/`; another `vendor/model`, `x-ai/` too, is OpenRouter's. */
function openRouterKeysFor(agent: AgentRosterEntry, model: string | undefined) {
  const own = agent.credentialProvider;
  if (!model?.includes("/") || !own || own === OWNER_KEYS_PROVIDER) return [];
  if (model.startsWith(`${own}/`) || nativeCatalogOffers(agent, model)) return [];
  return (agent.credentialChoices ?? []).filter(
    (choice) => choice.provider === OWNER_KEYS_PROVIDER && choice.kind === "api_key",
  );
}

/** Whether a named OpenRouter model has keys but no default among them, so the user picks. */
export function needsKeyPick(agent: AgentRosterEntry, target: RunTargetSelection): boolean {
  // A named credential is kept: the model picker never leaves an OpenRouter model on the
  // sign-in's (a search hit drops it, and switching back to the sign-in drops the model).
  if (target.credentialId || target.gateway) return false;
  const keys = openRouterKeysFor(agent, target.providerModelId);
  return keys.length > 0 && !keys.some((key) => key.preferred);
}

/** A native target names the roster's satisfying credential when it names
 *  none (488): a selection built before the roster had one self-heals. */
export function withSatisfyingCredential(
  agent: AgentRosterEntry | undefined,
  target: RunTargetSelection,
): RunTargetSelection {
  if (!agent || target.credentialId) return target;
  if (
    target.gateway === "litellm" &&
    target.providerModelId &&
    isSelfHostedAlias(target.providerModelId)
  ) {
    return target;
  }
  // The effective route, not the optional `gateway` field: a self-hosted alias
  // is a gateway route without it (Codex, 488).
  if (agentUsesGatewayRoute(agent, target.providerModelId, target.gateway)) return target;
  // STA-1482: a named OpenRouter model takes the default or only key, never the sign-in.
  const keys = openRouterKeysFor(agent, target.providerModelId);
  const key = keys.find((choice) => choice.preferred);
  const credentialId = keys.length > 0 ? key?.credentialId : agent.satisfyingCredentialId;
  const source = keys.length > 0 ? key?.source : agent.satisfyingCredentialSource;
  if (!credentialId) return target;
  return {
    ...target,
    credentialId,
    ...(target.credentialSource || !source ? {} : { credentialSource: source }),
  };
}

const SOURCE_KIND: Partial<Record<CredentialSource, CredentialKind>> = {
  byo_oauth: "oauth_subscription",
  byo_api_key: "api_key",
};

/** Derived from roster facts so a new provider or kind needs no web edit. */
export function nativeRouteLabel(agent?: AgentRosterEntry): string {
  if (!agent?.credentialProvider) return "Native credential";
  const provider = providerLabel(agent.credentialProvider);
  const kind =
    agent.credentialChoices?.find((choice) => choice.credentialId === agent.satisfyingCredentialId)?.kind ??
    SOURCE_KIND[agent.satisfyingCredentialSource ?? "unknown"] ??
    agent.credentialKinds[0];
  return kind ? `${provider} ${KIND_LABEL[kind]}` : `${provider} credential`;
}

/** A gateway row's provider, as the API stamps it from the provider registry;
 *  never parsed from `harborModelName` ("openai/cheaperinference/…" is CheaperInference). */
export function catalogModelProvider(
  model: Pick<AgentCatalogModel, "provider">,
): CredentialProvider | undefined {
  return model.provider || undefined;
}

/** "OpenRouter · owner's key": a gateway route named by its provider, never
 *  by the LiteLLM orchestration behind it (principal, 2026-09-16). */
export function ownerKeysRouteLabel(
  agent: AgentRosterEntry | undefined,
  providerModelId?: string,
): string {
  const row = agent?.gatewayModels?.models?.find(
    (model) => model.providerModelId === providerModelId,
  );
  if (row) return ownerKeysProviderLabel(catalogModelProvider(row));
  const smoke = providerModelId !== undefined && providerModelId === gatewayModelId(agent);
  return ownerKeysProviderLabel(smoke ? OWNER_KEYS_PROVIDER : undefined);
}

/** The owner's-key badge for one provider; an unknown provider is not
 *  guessed, the badge just says which key pays. */
export function ownerKeysProviderLabel(provider?: CredentialProvider): string {
  return provider ? `${providerLabel(provider)} · owner's key` : "Owner's key";
}

/** Whether a route runs on one of the caller's own saved keys: it names that key's
 *  credential, and the owner's keys name none. */
export function isByokRoute(
  route: AgentModelRoute,
): route is AgentModelRoute & { readonly credentialId: string } {
  return route.credentialId !== undefined;
}

/** "CheaperInference · main key": a user-funded gateway route by provider
 *  and credential label. */
export function byokRouteLabel(route: AgentModelRoute): string {
  const provider = route.provider ? providerLabel(route.provider) : "BYO key";
  return route.credentialLabel ? `${provider} · ${route.credentialLabel}` : provider;
}

function routingLabel(
  classification: AgentRosterEntry["routing"]["classification"],
): string {
  if (classification === "subscription-cli") return "subscription CLI";
  return classification.replaceAll("-", " ");
}

function mechanismLabel(
  mechanism: AgentRosterEntry["routing"]["routingMechanism"],
): string | undefined {
  if (!mechanism) return undefined;
  if (mechanism === "direct_litellm") return "direct LiteLLM";
  return mechanism.replaceAll("_", " ");
}

export function harnessOptionLabel(
  agent: AgentVerdict,
  reason?: string,
): string {
  const smoke = agent.routing.gatewaySmokeProven
    ? `gateway proven${agent.routing.gatewaySmokeModel ? ` via ${agent.routing.gatewaySmokeModel}` : ""}`
    : "smoke unproven";
  const selfHosted = agent.routing.selfHostedSmokeProven
    ? "; self-hosted proven"
    : "";
  const providers = agent.routing.acceptedProviders.length
    ? `source accepts ${agent.routing.acceptedProviders.join(", ")}; ${smoke}${selfHosted}`
    : `${agent.credentialProvider ?? "no proven provider"}${selfHosted}`;
  const route = routingLabel(agent.routing.classification);
  const mechanism = mechanismLabel(agent.routing.routingMechanism);
  const evidence =
    agent.routing.evidenceFreshness === "fresh"
      ? ""
      : agent.routing.evidenceFreshness === "stale"
        ? ` · stale evidence${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`
        : ` · evidence unavailable${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`;
  const blocker = agent.routing.gatewayBlocker
    ? ` · gateway blocked: ${agent.routing.gatewayBlocker}`
    : "";
  return `${agent.name} — ${providers} · ${route}${mechanism ? ` · ${mechanism}` : ""}${blocker}${evidence}${reason ? ` — ${reason}` : ""}`;
}

/** Friendly labels for catalog refusal reasons (ticket 191). */
const CATALOG_UNAVAILABLE_REASON_LABEL: Record<CatalogUnavailableReason, string> = {
  credential_unusable: "No usable credential to list models; add or replace one in Settings.",
  harbor_unavailable: "Harbor is unavailable.",
  provider_timeout: "The provider timed out.",
  provider_rate_limited: "The provider is rate-limited; try again shortly.",
  provider_unavailable: "The provider is unavailable.",
  invalid_response: "The provider returned an unreadable response.",
  response_too_large: "The provider's response was too large to read.",
  connector_replaced: "The relay connection changed mid-fetch.",
  cache_expired: "The cached catalog expired before it could refresh.",
  platform_key_missing: "The operator has not added an API key; models cannot be enumerated.",
  listing_unsupported: "This credential's provider has no account listing.",
  listing: "The main VM is listing this sign-in's models…",
  listing_timed_out: "The main VM could not list this sign-in's models; refresh to retry.",
  platform_key_unusable:
    "The provider rejected the operator's enumeration key; only the operator can fix this.",
};

/** `provider` names the provider in operator-key refusal messages. */
export function catalogUnavailableReasonLabel(
  reason: CatalogUnavailableReason | string | undefined,
  provider?: CredentialProvider,
): string | undefined {
  if (!reason) return undefined;
  if (reason === "platform_key_missing" && provider) {
    return `The operator has not added an API key for ${providerLabel(provider)}; models cannot be enumerated.`;
  }
  if (reason === "platform_key_unusable" && provider) {
    return `${providerLabel(provider)} rejected the operator's enumeration key; only the operator can fix this.`;
  }
  if (!Object.hasOwn(CATALOG_UNAVAILABLE_REASON_LABEL, reason)) return undefined;
  return CATALOG_UNAVAILABLE_REASON_LABEL[reason as CatalogUnavailableReason];
}

/** Why a key's catalog could not be read, as a launch refusal shows it after the key's label. */
export function catalogUnavailableText(
  reason: CatalogUnavailableReason | string | undefined,
  provider?: CredentialProvider,
): string {
  return catalogUnavailableReasonLabel(reason, provider) ?? reason ?? "catalog unavailable";
}

/** Build the disabled option reason for an unrouted catalog harness. */
function catalogEntryReason(item: AgentCatalogEntry): string {
  if (item.blockers.length > 0) return item.blockers.join("; ");
  if (item.status === "validated" || item.origin === "harbor_native") {
    return `Catalog status: ${item.status}; not in the runnable roster.`;
  }
  return `Catalog status: ${item.status}; no Harbor runtime integration yet.`;
}

/** Append catalog harnesses missing from the roster as unavailable options. */
export function withCatalogHarnesses(
  verdicts: readonly AgentVerdict[],
  catalogItems: readonly AgentCatalogEntry[] | undefined,
  unreadable: readonly UnreadableAgent[] = [],
): readonly AgentVerdict[] {
  if (!catalogItems?.length) return verdicts;
  const seen = new Set<string>();
  for (const agent of verdicts) seen.add(agent.name);
  for (const agent of unreadable) seen.add(agent.name);
  const extras: AgentVerdict[] = [];
  for (const item of catalogItems) {
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    extras.push({
      name: item.id,
      state: "unavailable",
      credentialKinds: [],
      reason: catalogEntryReason(item),
      routing: {
        classification: "unproven",
        acceptedProviders: [],
        credentialChannel: "undetermined",
        evidenceFreshness: "unavailable",
      },
    });
  }
  return extras.length > 0 ? [...verdicts, ...extras] : verdicts;
}

/** Merge catalog harnesses once the roster settles or keeps cached rows across refetch errors. */
export function selectorVerdictsWithCatalog(
  roster: {
    isPending: boolean;
    isError: boolean;
    verdicts: readonly AgentVerdict[];
    unreadable: readonly UnreadableAgent[];
  },
  catalogItems: readonly AgentCatalogEntry[] | undefined,
  enabled = true,
): readonly AgentVerdict[] {
  if (!enabled || roster.isPending) return roster.verdicts;
  const hasRosterCache = roster.verdicts.length > 0 || roster.unreadable.length > 0;
  if (roster.isError && !hasRosterCache) return roster.verdicts;
  return withCatalogHarnesses(roster.verdicts, catalogItems, roster.unreadable);
}
