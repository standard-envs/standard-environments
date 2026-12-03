import type { EndpointModel, ModelEndpoint } from "@/contracts";

/** One active alias-replacement bridge for a Studio model awaiting live feed catch-up. */
export interface StudioAliasHandoff {
  readonly endpointId: string;
  readonly modelId: string;
  /** Deduplicated superseded feed aliases (non-empty and never containing `model.gatewayAlias`). */
  readonly supersededAliases: readonly string[];
  /** Latest authorized owner-detail model snapshot (always carries `loadOptions`). */
  readonly model: EndpointModel;
}

/** Scope-bound state machine holding at most one handoff per `(endpointId, modelId)`. */
export interface StudioAliasHandoffState {
  readonly scope: string;
  readonly entries: readonly StudioAliasHandoff[];
}

/** Construct an idle handoff state bound to *scope*. */
export function emptyStudioAliasHandoffState(scope: string): StudioAliasHandoffState {
  return { scope, entries: [] };
}

/** True when *entry* targets the same `(endpointId, modelId)` identity. */
function sameModelKey(entry: StudioAliasHandoff, endpointId: string, modelId: string): boolean {
  return entry.endpointId === endpointId && entry.modelId === modelId;
}

/** Deduplicate alias strings in insertion order while excluding *targetAlias*. */
function buildSupersededAliases(candidates: readonly string[], targetAlias: string): string[] {
  const result: string[] = [];
  for (const alias of candidates) {
    if (alias !== targetAlias && !result.includes(alias)) result.push(alias);
  }
  return result;
}

/** Transition on `SAVE_CONFIRMED(endpoint, previous)`: record, chain, refresh, or retire one model handoff. */
export function recordStudioAliasHandoff(
  state: StudioAliasHandoffState,
  endpoint: ModelEndpoint,
  previous: EndpointModel,
): StudioAliasHandoffState {
  const existing = state.entries.find(/** Locate any existing bridge for this model. */ (entry) =>
    sameModelKey(entry, endpoint.id, previous.modelId));
  const others = existing
    ? state.entries.filter(/** Exclude the replaced entry. */ (entry) =>
      !sameModelKey(entry, endpoint.id, previous.modelId))
    : state.entries;
  const nextModel = endpoint.models.find(/** Locate the model returned by owner detail. */ (candidate) =>
    candidate.modelId === previous.modelId);
  if (endpoint.revokedAt || !nextModel?.loadOptions) {
    return existing ? { scope: state.scope, entries: others } : state;
  }
  const candidates = existing
    ? [...existing.supersededAliases, existing.model.gatewayAlias, previous.gatewayAlias]
    : [previous.gatewayAlias];
  const supersededAliases = buildSupersededAliases(candidates, nextModel.gatewayAlias);
  if (supersededAliases.length === 0) {
    return existing ? { scope: state.scope, entries: others } : state;
  }
  const updated: StudioAliasHandoff = {
    endpointId: endpoint.id,
    modelId: nextModel.modelId,
    supersededAliases,
    model: nextModel,
  };
  return { scope: state.scope, entries: [...others, updated] };
}

/** True while a bridging entry remains anchored to an active superseded feed row and selected alias. */
function isEntryStillAnchored(
  entry: StudioAliasHandoff,
  liveEndpoints: readonly ModelEndpoint[],
  selectedAliases: readonly (string | undefined)[],
): boolean {
  const liveEndpoint = liveEndpoints.find(/** Match the entry's endpoint in the live feed. */ (candidate) =>
    candidate.id === entry.endpointId);
  if (!liveEndpoint || liveEndpoint.revokedAt) return false;
  const liveModel = liveEndpoint.models.find(/** Match the entry's model in the live feed. */ (candidate) =>
    candidate.modelId === entry.modelId);
  if (!liveModel?.loadOptions) return false;
  if (!entry.supersededAliases.includes(liveModel.gatewayAlias)) return false;
  return selectedAliases.includes(entry.model.gatewayAlias)
    || entry.supersededAliases.some(/** Keep entry during pre-rekey render while a superseded alias is still selected. */ (alias) =>
      selectedAliases.includes(alias));
}

/** Transition on `OBSERVE(liveEndpoints, selectedAliases, scope)`: clear on scope change and retire unanchored entries. */
export function observeStudioAliasHandoff(
  state: StudioAliasHandoffState,
  liveEndpoints: readonly ModelEndpoint[],
  selectedAliases: readonly (string | undefined)[],
  scope: string,
): StudioAliasHandoffState {
  if (state.scope !== scope) return emptyStudioAliasHandoffState(scope);
  if (state.entries.length === 0) return state;
  const surviving = state.entries.filter(/** Keep only entries still bridging an active superseded feed row. */ (entry) =>
    isEntryStillAnchored(entry, liveEndpoints, selectedAliases));
  return surviving.length === state.entries.length ? state : { scope, entries: surviving };
}

/** Project *rows* with active bridging entries substituted wherever a live row still carries a superseded alias. */
export function reconcileStudioAliasHandoff(
  state: StudioAliasHandoffState,
  rows: readonly ModelEndpoint[],
): readonly ModelEndpoint[] {
  if (state.entries.length === 0) return rows;
  return rows.map(/** Substitute bridged model facts on unrevoked endpoints. */ (endpoint) => {
    if (endpoint.revokedAt) return endpoint;
    let changed = false;
    const models = endpoint.models.map(/** Replace any model row still carrying a superseded alias. */ (model) => {
      if (!model.loadOptions) return model;
      const match = state.entries.find(/** Match an active handoff covering this live model alias. */ (entry) =>
        sameModelKey(entry, endpoint.id, model.modelId)
        && entry.supersededAliases.includes(model.gatewayAlias));
      if (!match) return model;
      changed = true;
      return match.model;
    });
    return changed ? { ...endpoint, models } : endpoint;
  });
}
