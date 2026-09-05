import type { AgentCatalogModel, AgentRosterEntry } from "@/contracts";
import { gatewayModelId } from "@/lib/harness-routing";

export type ModelRoute = "direct" | "platform";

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
  readonly routes: readonly ModelRoute[];
}

function toOption(
  model: AgentCatalogModel,
  route: ModelRoute,
): OpenRouterModelOption {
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
  };
}

function idOnlyOption(id: string, route: ModelRoute): OpenRouterModelOption {
  return { providerModelId: id, displayName: id, available: true, routes: [route] };
}

/** The native OpenRouter catalog already embedded in the roster response —
 *  the local fallback source when no live search result is in play. */
export function directModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  if (agent.modelCatalog.models) {
    return agent.modelCatalog.models.map((model) => toOption(model, "direct"));
  }
  return agent.modelCatalog.choices.map((id) => idOnlyOption(id, "direct"));
}

/** Platform LiteLLM routes: the proven proxy catalog plus the retained
 *  gateway-smoke model, never a direct OpenRouter route. */
export function platformModelOptions(
  agent: AgentRosterEntry,
): readonly OpenRouterModelOption[] {
  const options: OpenRouterModelOption[] = [];
  if (agent.gatewayModels?.models) {
    options.push(
      ...agent.gatewayModels.models.map((model) => toOption(model, "platform")),
    );
  } else if (agent.gatewayModels?.choices) {
    options.push(
      ...agent.gatewayModels.choices.map((id) => idOnlyOption(id, "platform")),
    );
  }
  const smoke = gatewayModelId(agent);
  if (smoke && !options.some((option) => option.providerModelId === smoke)) {
    options.push(idOnlyOption(smoke, "platform"));
  }
  return options;
}

/** One row per model id: routes union, availability the OR of every source,
 *  richer (real) display names win over an id echoed back as a name. */
export function mergeModelOptions(
  ...groups: readonly (readonly OpenRouterModelOption[])[]
): OpenRouterModelOption[] {
  const byId = new Map<string, OpenRouterModelOption>();
  for (const group of groups) {
    for (const option of group) {
      const existing = byId.get(option.providerModelId);
      if (!existing) {
        byId.set(option.providerModelId, option);
        continue;
      }
      const richer =
        existing.displayName !== existing.providerModelId ? existing : option;
      byId.set(option.providerModelId, {
        ...richer,
        available: existing.available || option.available,
        routes: [...new Set([...existing.routes, ...option.routes])],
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
