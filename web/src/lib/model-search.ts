import type { AgentCatalogModel, AgentRosterEntry, CatalogFreshness } from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import {
  PLATFORM_KEY_PROVIDER,
  catalogModelProvider,
  gatewayModelId,
} from "@/lib/harness-routing";

export type ModelRoute = "direct" | "platform" | "byo_api_key";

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
    harborModelName: option.providerModelId,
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

/** Platform-key gateway routes, gated like `agentOffersGatewayModel` -- "stale"
 *  still offers, only "unavailable" empties the proxy catalog rows. */
export function platformModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  if (agent.state !== "available") return [];
  const options: OpenRouterModelOption[] = [];
  const catalog = agent.gatewayModels;
  if (catalog && catalog.freshness !== "unavailable") {
    if (catalog.models) {
      options.push(
        ...catalog.models.map((model) =>
          catalogModelToOption(model, "platform", catalog.freshness),
        ),
      );
    } else if (catalog.choices) {
      options.push(
        ...catalog.choices.map((id) => idOnlyOption(id, "platform")),
      );
    }
  }
  // An unstamped platform row (choices-only catalog, retained smoke model) is
  // the platform key's provider (Codex, PR 412 r2; PR 413 r14).
  const smoke = gatewayModelId(agent);
  const stamped = options.map((option) =>
    option.provider ? option : { ...option, provider: PLATFORM_KEY_PROVIDER },
  );
  if (smoke && !stamped.some((option) => option.providerModelId === smoke)) {
    stamped.push({ ...idOnlyOption(smoke, "platform"), provider: PLATFORM_KEY_PROVIDER });
  }
  return stamped;
}

/** User-funded LiteLLM rows remain distinct from an equal Platform model. */
export function byokModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  if (agent.state !== "available") return [];
  return (agent.modelRoutes ?? []).flatMap((route) => {
    if (
      route.fundingRoute !== "byo_api_key" ||
      !route.credentialId ||
      route.catalog.freshness === "unavailable"
    ) {
      return [];
    }
    const options = route.catalog.models
      ? route.catalog.models.map((model) =>
          catalogModelToOption(model, "byo_api_key", route.catalog.freshness),
        )
      : route.catalog.choices.map((id) => idOnlyOption(id, "byo_api_key"));
    return options.map((option) => ({
      ...option,
      credentialId: route.credentialId,
      ...(route.provider ? { credentialProvider: route.provider } : {}),
      ...(route.credentialLabel
        ? { credentialLabel: route.credentialLabel }
        : {}),
    }));
  });
}

/** Overlays a live per-credential listing onto the roster's id-only BYOK
 *  choices (ticket 424). A listing names models by `harborModelName`, the
 *  same prefixed id the roster's `choices` carry and the run submits, so the
 *  option keeps its id and gains the listing's metadata; an unavailable
 *  listing is the credential's own verdict and drops its rows, and a fresh
 *  listing drops the rows it no longer names. */
export function byokModelOptionsWithListings(
  agent: AgentRosterEntry,
  listings: ReadonlyMap<string, CredentialModelListing>,
): readonly OpenRouterModelOption[] {
  const fromRoster = byokModelOptions(agent).flatMap((option) => {
    if (!option.credentialId) return [option];
    const listing = listings.get(option.credentialId);
    if (!listing) return [option];
    if (listing.freshness === "unavailable") return [];
    const priced = listing.items.find(
      (model) => model.harborModelName === option.providerModelId,
    );
    // A fresh listing is the whole account: a roster model missing from it
    // is gone (Codex r2); a stale one keeps the id-only fallback.
    if (!priced) return listing.freshness === "fresh" ? [] : [option];
    return [
      {
        ...catalogModelToOption(
          priced,
          "byo_api_key",
          listing.freshness ?? option.sourceFreshness,
        ),
        providerModelId: option.providerModelId,
        credentialId: option.credentialId,
        ...(option.credentialProvider
          ? { credentialProvider: option.credentialProvider }
          : {}),
        ...(option.credentialLabel ? { credentialLabel: option.credentialLabel } : {}),
      },
    ];
  });
  // A fresh listing is the whole account (Codex r4): models it names that the
  // roster snapshot never carried are selectable too.
  // Deduplicated per credential (Codex r6): credential B's newly listed
  // model is a row even when credential A's roster already names it.
  const named = new Set(
    fromRoster.map((option) => `${option.credentialId}\u0000${option.providerModelId}`),
  );
  const fromListings = (agent.modelRoutes ?? []).flatMap((route) => {
    if (route.fundingRoute !== "byo_api_key" || !route.credentialId) return [];
    const listing = listings.get(route.credentialId);
    if (listing?.freshness !== "fresh") return [];
    const credentialId = route.credentialId;
    return listing.items
      .filter((model) => !named.has(`${credentialId}\u0000${model.harborModelName}`))
      .map((model) => ({
        ...catalogModelToOption(model, "byo_api_key", listing.freshness),
        providerModelId: model.harborModelName,
        credentialId: route.credentialId as string,
        ...(route.provider ? { credentialProvider: route.provider } : {}),
        ...(route.credentialLabel ? { credentialLabel: route.credentialLabel } : {}),
      }));
  });
  return [...fromRoster, ...fromListings];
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
      const routeIdentity = option.credentialId
        ? `\u0000byok:${option.credentialId}`
        : "";
      const key = `${option.providerModelId}${routeIdentity}`;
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

function tier(option: OpenRouterModelOption, needle: string): 0 | 1 | 2 {
  const haystacks = [
    option.providerModelId.toLowerCase(),
    option.displayName.toLowerCase(),
  ];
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
      (!needle ||
        option.providerModelId.toLowerCase().includes(needle) ||
        option.displayName.toLowerCase().includes(needle)),
  );
  if (!needle) return matched;
  return [...matched].sort((left, right) => {
    const delta = tier(left, needle) - tier(right, needle);
    return delta !== 0 ? delta : left.providerModelId.localeCompare(right.providerModelId);
  });
}
