import type { AgentCatalogModel, AgentRosterEntry, CatalogFreshness } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import {
  OWNER_KEYS_PROVIDER,
  catalogModelMatchesId,
  catalogModelProvider,
  currentListing,
  ownKeyModels,
  gatewayModelId,
  isByokRoute,
} from "@/lib/harness-routing";

export type ModelRoute = "direct" | "owner_keys" | "byo_api_key";

/** One OpenRouter model id, deduplicated across every route that offers it
 *  (ticket 169 §4) — never a separate row per route. */
export interface OpenRouterModelOption {
  readonly providerModelId: string;
  readonly displayName: string;
  readonly isFree?: boolean;
  readonly price?: AgentCatalogModel["price"];
  readonly contextLength?: number | null;
  readonly inputModalities?: readonly string[];
  readonly outputModalities?: readonly string[];
  readonly supportedParameters?: readonly string[];
  readonly available: boolean;
  readonly availabilityReason?: string;
  /** True when the current live OpenRouter response supplied the refusal. */
  readonly availabilityReasonFromLive?: boolean;
  readonly routes: readonly ModelRoute[];
  /** Gateway provider id from the Harbor model name (`openrouter/<id>`);
   *  drives the picker's group and route badge. */
  readonly provider?: string;
  /** Runs on the caller's own server through the gateway; grouped ahead of
   *  every provider catalog. */
  readonly selfHosted?: boolean;
  /** Present only for a user-funded gateway route. */
  readonly credentialId?: string;
  /** The fresh entry behind this key's option, independent of its displayed spelling. */
  readonly ownKeyModel?: AgentCatalogModel;
  readonly credentialProvider?: string;
  readonly credentialLabel?: string;
  /** The freshest catalog that actually offered this option (PR 236,
   *  Greptile P1) -- carried through to the launch target as proof. */
  readonly sourceFreshness?: CatalogFreshness;
  /** Catalog tiers of the offering model, so a pick beyond the embedded page
   *  still drives catalog-bound launch options (Devin, PR 388). */
  readonly efforts?: readonly string[];
  readonly defaultEffort?: string;
}

const FRESHNESS_RANK: Record<CatalogFreshness, number> = {
  fresh: 2,
  stale: 1,
  unavailable: 0,
};

/** The best (freshest) of two sources' freshness -- mirrors the `available`
 *  OR-rescue below: one fresh source is enough to trust the option. */
function betterFreshness(
  a: CatalogFreshness | undefined,
  b: CatalogFreshness | undefined,
): CatalogFreshness | undefined {
  if (!a) return b;
  if (!b) return a;
  return FRESHNESS_RANK[a] >= FRESHNESS_RANK[b] ? a : b;
}

/** Exported for the combobox's live-page overlay -- the same per-model shape
 *  either source of "direct" rows must produce. */
export function catalogModelToOption(
  model: AgentCatalogModel,
  route: ModelRoute,
  sourceFreshness?: CatalogFreshness,
): OpenRouterModelOption {
  const provider = catalogModelProvider(model);
  return {
    providerModelId: model.providerModelId,
    displayName: model.displayName,
    isFree: model.isFree,
    price: model.price,
    contextLength: model.contextLength,
    inputModalities: model.inputModalities,
    outputModalities: model.outputModalities,
    supportedParameters: model.supportedParameters,
    available: model.available,
    ...(model.availabilityReason
      ? { availabilityReason: model.availabilityReason }
      : {}),
    routes: [route],
    ...(provider ? { provider } : {}),
    ...(sourceFreshness ? { sourceFreshness } : {}),
    efforts: model.efforts,
    ...(model.defaultEffort ? { defaultEffort: model.defaultEffort } : {}),
  };
}

/** The catalog model a live-search pick stands for; an id-only option has no tiers. */
export function liveModelFromOption(option: OpenRouterModelOption): AgentCatalogModel {
  return {
    providerModelId: option.providerModelId,
    harborModelName: option.ownKeyModel?.harborModelName ?? option.providerModelId,
    ...(option.provider ? { provider: option.provider } : {}),
    displayName: option.displayName,
    contextLength: option.contextLength ?? null,
    inputModalities: option.inputModalities ?? [],
    outputModalities: option.outputModalities ?? [],
    supportedParameters: option.supportedParameters ?? [],
    price: option.price ?? null,
    efforts: option.efforts ?? [],
    ...(option.defaultEffort ? { defaultEffort: option.defaultEffort } : {}),
    isFree: option.isFree ?? false,
    available: option.available,
  };
}

/** Exported so a picker can pin a selected id it has no metadata for yet. */
export function idOnlyOption(id: string, route: ModelRoute): OpenRouterModelOption {
  return { providerModelId: id, displayName: id, available: true, routes: [route] };
}

/** The embedded direct catalog, gated like `agentOffersModel` (169 §2); a
 *  gateway-proven row's catalog is platform-owned, so it is never "direct" (193). */
export function directModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  if (agent.state !== "available" || agent.modelCatalog.state === "gateway_proven") {
    return [];
  }
  if (agent.modelCatalog.models) {
    const catalogFresh = agent.modelCatalog.freshness === "fresh";
    return agent.modelCatalog.models.map((model) => {
      const option = catalogModelToOption(model, "direct", agent.modelCatalog.freshness);
      if (catalogFresh) return option;
      return {
        ...option,
        available: false,
        availabilityReason:
          option.availabilityReason ?? agent.modelCatalog.reason,
      };
    });
  }
  return agent.modelCatalog.choices.map((id) => idOnlyOption(id, "direct"));
}

/** Owner's-key gateway routes, gated like `agentOffersGatewayModel` -- "stale"
 *  still offers, only "unavailable" empties the proxy catalog rows. */
export function ownerKeysModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  if (agent.state !== "available") return [];
  const options: OpenRouterModelOption[] = [];
  const catalog = agent.gatewayModels;
  if (catalog && catalog.freshness !== "unavailable") {
    if (catalog.models) {
      options.push(
        ...catalog.models.map((model) =>
          catalogModelToOption(model, "owner_keys", catalog.freshness),
        ),
      );
    } else if (catalog.choices) {
      options.push(
        ...catalog.choices.map((id) => idOnlyOption(id, "owner_keys")),
      );
    }
  }
  // An unstamped owner's-key row (choices-only catalog, retained smoke model) takes
  // the owner's keys provider.
  const smoke = gatewayModelId(agent);
  const stamped = options.map((option) =>
    option.provider ? option : { ...option, provider: OWNER_KEYS_PROVIDER },
  );
  if (smoke && !stamped.some((option) => option.providerModelId === smoke)) {
    stamped.push({ ...idOnlyOption(smoke, "owner_keys"), provider: OWNER_KEYS_PROVIDER });
  }
  return stamped;
}

/** User-funded LiteLLM rows remain distinct from an equal Platform model. */
export function byokModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  return byokModelOptionsWithListings(agent, new Map());
}

/** The same Harbor model on two credentials can have different prices and availability. */
export function modelOptionKey(option: OpenRouterModelOption): string {
  return option.credentialId
    ? `${option.ownKeyModel?.harborModelName ?? option.providerModelId}\u0000byok:${option.credentialId}`
    : option.providerModelId;
}

/** Preserve roster order and append each fresh listing's remaining models once. */
export function byokModelOptionsWithListings(
  agent: AgentRosterEntry,
  listings: ReadonlyMap<string, CredentialModelListing>,
): readonly OpenRouterModelOption[] {
  if (agent.state !== "available") return [];
  const held = new Map<string, OpenRouterModelOption>();
  const extra = new Map<string, OpenRouterModelOption>();
  for (const route of agent.modelRoutes ?? []) {
    if (!isByokRoute(route)) continue;
    const { catalog, credentialId } = route;
    const listing = currentListing(route, listings.get(credentialId));
    const freshness = listing?.freshness ?? catalog.freshness;
    if (freshness === "unavailable" || (catalog.freshness === "unavailable" && freshness !== "fresh")) continue;
    const key = { credentialId, credentialProvider: route.provider, credentialLabel: route.credentialLabel };
    const items = listing?.freshness === "fresh" ? listing.items : catalog.models;
    if (items && freshness === "fresh") {
      const { models, byId } = ownKeyModels(agent, route, items);
      const ids = catalog.models?.map((model) => model.harborModelName) ?? catalog.choices;
      /** Mark roster entries first so later listing-only models follow the roster. */
      function add(model: AgentCatalogModel, group: Map<string, OpenRouterModelOption>) {
        const option = { ...catalogModelToOption(model, "byo_api_key", freshness), ...key, ownKeyModel: model };
        group.set(modelOptionKey(option), option);
      }
      const remaining = new Set(models);
      for (const id of ids) {
        const model = byId.get(id);
        if (model && remaining.delete(model)) add(model, held);
      }
      for (const model of remaining) add(model, extra);
      continue;
    }
    // A stale response can price an existing ID but cannot add choices. _own_key_route embeds
    // models only on whole, fresh stored cards, whose account lists have no expiry.
    const options = catalog.models
      ? catalog.models.map((model) => catalogModelToOption(model, "byo_api_key", catalog.freshness))
      : catalog.choices.map((id) => idOnlyOption(id, "byo_api_key"));
    for (const option of options) {
      const providerModelId = option.providerModelId;
      const priced = listing?.items.find((model) => catalogModelMatchesId(model, providerModelId));
      const base = priced ? catalogModelToOption(priced, "byo_api_key", freshness) : option;
      const row = { ...base, ...key, providerModelId };
      held.set(modelOptionKey(row), row);
    }
  }
  for (const [id, option] of extra) if (!held.has(id)) held.set(id, option);
  return [...held.values()];
}

/** Whether an option carries real metadata, not just its id echoed back as
 *  a display name (`idOnlyOption`'s shape). */
function hasMetadata(option: OpenRouterModelOption): boolean {
  return option.displayName !== option.providerModelId;
}

/** One row per model id: routes union, the OR of every source's availability,
 *  and a later real-metadata option overrides pricing/capabilities (Codex P2). */
export function mergeModelOptions(
  ...groups: readonly (readonly OpenRouterModelOption[])[]
): OpenRouterModelOption[] {
  const byId = new Map<string, OpenRouterModelOption>();
  for (const group of groups) {
    for (const option of group) {
      const key = modelOptionKey(option);
      const existing = byId.get(key);
      if (!existing) {
        byId.set(key, option);
        continue;
      }
      const base = hasMetadata(option) ? option : existing;
      byId.set(key, {
        ...base,
        available: existing.available || option.available,
        routes: [...new Set([...existing.routes, ...option.routes])],
        sourceFreshness: betterFreshness(existing.sourceFreshness, option.sourceFreshness),
      });
    }
  }
  return [...byId.values()];
}

/** Both supported spellings remain searchable when this box displays the saved one. */
export function modelOptionIds(option: OpenRouterModelOption): string[] {
  const model = option.ownKeyModel;
  return model ? [model.harborModelName, model.gatewaySelectionId ?? model.providerModelId] : [option.providerModelId];
}

/** Search model IDs and the display name with the same casing policy. */
function searchTerms(option: OpenRouterModelOption): string[] {
  return [...modelOptionIds(option), option.displayName].map((term) => term.toLowerCase());
}

/** Exact spelling ranks ahead of a prefix or substring. */
function tier(option: OpenRouterModelOption, needle: string): 0 | 1 | 2 {
  const haystacks = searchTerms(option);
  if (haystacks.some((haystack) => haystack === needle)) return 0;
  if (haystacks.some((haystack) => haystack.startsWith(needle))) return 1;
  return 2;
}

export interface ModelSearchFilter {
  readonly query?: string;
  readonly freeOnly?: boolean;
}

/** Case-insensitive over id and display name: exact, then prefix, then
 *  substring, alphabetical within a tier -- mirrors the server (ticket 169). */
export function rankAndFilterModelOptions(
  options: readonly OpenRouterModelOption[],
  { query, freeOnly = false }: ModelSearchFilter = {},
): OpenRouterModelOption[] {
  const needle = query?.trim().toLowerCase() ?? "";
  const matched = options.filter(
    (option) =>
      (!freeOnly || option.isFree) &&
      (!needle || searchTerms(option).some((term) => term.includes(needle))),
  );
  if (!needle) return matched;
  return [...matched].sort((left, right) => {
    const delta = tier(left, needle) - tier(right, needle);
    return delta !== 0 ? delta : left.providerModelId.localeCompare(right.providerModelId);
  });
}
