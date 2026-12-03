import type { EndpointModel, ModelEndpoint, RunTargetSelection } from "@/contracts";
import { findStudioLoadModel, isSelfHostedAlias } from "@/lib/self-hosted";

export interface SupersededStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly previousAliases: Set<string>;
}

export interface FailedStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly previousAliases: Set<string>;
  readonly error: unknown;
}

export interface PendingStudioRefresh {
  readonly endpointId: string;
  readonly modelId: string;
  readonly gatewayAlias: string;
  readonly promise: Promise<void>;
}

export interface StudioSave {
  rekeyed: boolean;
  readonly verifiedModels: Set<string>;
  readonly superseded: Map<string, SupersededStudioRefresh>;
  readonly failedRefreshes: Map<string, FailedStudioRefresh>;
  readonly endpoints: Map<string, ModelEndpoint>;
}

export interface ReconcileModelSpec {
  readonly modelId: string;
  readonly liveModel?: EndpointModel;
  readonly extraPreviousAliases: readonly string[];
  readonly requirePresent?: boolean;
}

/** Create a fresh per-launch Studio verification tracker. */
export function createStudioSave(): StudioSave {
  return {
    rekeyed: false,
    verifiedModels: new Set(),
    superseded: new Map(),
    failedRefreshes: new Map(),
    endpoints: new Map(),
  };
}

/** Add *selectedModel* into a keyed refresh map, preserving any earlier aliases for that model. */
export function recordUnverifiedStudioModel(
  target: Map<string, SupersededStudioRefresh>,
  endpointId: string,
  selectedModel: EndpointModel,
): void {
  const key = `${endpointId}:${selectedModel.modelId}`;
  const entry = target.get(key)
    ?? { endpointId, modelId: selectedModel.modelId, previousAliases: new Set<string>() };
  entry.previousAliases.add(selectedModel.gatewayAlias);
  target.set(key, entry);
}

/** Record a stale refresh on *save* so a joined launch re-verifies against its own model snapshot. */
export function recordSupersededRefresh(
  save: StudioSave | null,
  endpointId: string,
  selectedModel: EndpointModel,
): void {
  if (!save) return;
  recordUnverifiedStudioModel(save.superseded, endpointId, selectedModel);
}

/** Record a same-selection refresh failure on *save* so a joined launch cannot ignore it. */
export function recordFailedRefresh(
  save: StudioSave | null,
  endpointId: string,
  selectedModel: EndpointModel,
  error: unknown,
): void {
  if (!save) return;
  const key = `${endpointId}:${selectedModel.modelId}`;
  const previousAliases = save.failedRefreshes.get(key)?.previousAliases ?? new Set<string>();
  previousAliases.add(selectedModel.gatewayAlias);
  save.failedRefreshes.set(key, { endpointId, modelId: selectedModel.modelId, previousAliases, error });
}

/** Return the 8-hex endpoint prefix used in self-hosted gateway aliases (`sh-<8hex>-...`). */
function endpointPrefix(endpointId: string): string {
  return endpointId.replace(/-/g, "").slice(0, 8).toLowerCase();
}

/** Build a predicate matching only Studio models used by the captured launch targets and judge. */
function buildLaunchStudioMatcher(
  launchAliases: ReadonlySet<string>,
  endpointSnapshots: readonly (readonly ModelEndpoint[])[],
) {
  const launchModelKeys = new Set<string>();
  const unresolvedEndpointPrefixes = new Set<string>();
  for (const alias of launchAliases) {
    let matched = false;
    for (const snapshot of endpointSnapshots) {
      const match = findStudioLoadModel(snapshot, alias);
      if (match) {
        launchModelKeys.add(`${match.endpointId}:${match.model.modelId}`);
        matched = true;
      }
    }
    // A roster or judge catalog can expose a renamed Studio alias before the endpoint feed catches up.
    if (!matched && isSelfHostedAlias(alias)) {
      unresolvedEndpointPrefixes.add(alias.slice(3, 11));
    }
  }
  /** True when a Studio refresh entry targets a model used by this launch. */
  return (endpointId: string, modelId: string, aliases: Iterable<string>): boolean => {
    if (launchModelKeys.has(`${endpointId}:${modelId}`)) return true;
    if (unresolvedEndpointPrefixes.has(endpointPrefix(endpointId))) return true;
    for (const alias of aliases) {
      if (launchAliases.has(alias)) return true;
    }
    return false;
  };
}

/** Save mounted Studio forms, await matching refreshes, and concurrently re-verify unverified models. */
export async function verifyLaunchStudioRefreshes(options: {
  readonly groups: readonly (readonly RunTargetSelection[])[];
  readonly judgeBackend: string;
  readonly judgeModel: string;
  readonly endpoints: readonly ModelEndpoint[];
  readonly freshRestEndpoints: () => readonly ModelEndpoint[] | undefined;
  readonly saveModelSettings: (aliasGroups: readonly (readonly string[])[]) => Promise<void>;
  readonly pendingStudioRefreshes: ReadonlySet<PendingStudioRefresh>;
  readonly unverifiedStudioModels: ReadonlyMap<string, SupersededStudioRefresh>;
  readonly save: StudioSave;
  readonly stale: () => boolean;
  readonly fetchEndpoint: (endpointId: string) => Promise<ModelEndpoint>;
  readonly applyEndpointDetail: (
    current: ModelEndpoint,
    save: StudioSave | null,
    modelsToReconcile: readonly ReconcileModelSpec[],
  ) => void;
}): Promise<boolean> {
  const {
    groups,
    judgeBackend,
    judgeModel,
    endpoints,
    freshRestEndpoints,
    saveModelSettings,
    pendingStudioRefreshes,
    unverifiedStudioModels,
    save,
    stale,
    fetchEndpoint,
    applyEndpointDetail,
  } = options;
  const launchAliasGroups = groups.map(/** Collect selected target and Studio judge aliases per sibling group. */ (group) => [
    ...group.flatMap(/** Extract selected target alias when present. */ (target) => (target.providerModelId ? [target.providerModelId] : [])),
    ...(judgeBackend && judgeModel ? [judgeModel] : []),
  ]);
  const launchAliases = new Set(launchAliasGroups.flat());
  const currentRestEndpoints = freshRestEndpoints();
  const usesLaunchStudioModel = buildLaunchStudioMatcher(
    launchAliases,
    currentRestEndpoints ? [endpoints, currentRestEndpoints] : [endpoints],
  );
  await saveModelSettings(launchAliasGroups);
  for (;;) {
    const matching = [...pendingStudioRefreshes].filter(
      /** Keep only pending refreshes for Studio models used by this launch. */
      (entry) => usesLaunchStudioModel(entry.endpointId, entry.modelId, [entry.gatewayAlias]),
    );
    if (matching.length === 0) break;
    await Promise.all(matching.map(/** Propagate any rejection from a matching pending refresh. */ (entry) => entry.promise));
  }
  if (stale()) return false;
  for (const [key, failure] of save.failedRefreshes) {
    if (save.verifiedModels.has(key)) continue;
    if (usesLaunchStudioModel(failure.endpointId, failure.modelId, failure.previousAliases)) {
      throw failure.error;
    }
  }
  const mergedPending = new Map<string, SupersededStudioRefresh>();
  for (const source of [save.superseded, unverifiedStudioModels]) {
    for (const [key, entry] of source) {
      if (save.verifiedModels.has(key)) continue;
      if (!usesLaunchStudioModel(entry.endpointId, entry.modelId, entry.previousAliases)) continue;
      const existing = mergedPending.get(key)
        ?? { endpointId: entry.endpointId, modelId: entry.modelId, previousAliases: new Set<string>() };
      for (const alias of entry.previousAliases) existing.previousAliases.add(alias);
      mergedPending.set(key, existing);
    }
  }
  const pendingByEndpoint = new Map<string, SupersededStudioRefresh[]>();
  for (const entry of mergedPending.values()) {
    const list = pendingByEndpoint.get(entry.endpointId) ?? [];
    list.push(entry);
    pendingByEndpoint.set(entry.endpointId, list);
  }
  if (pendingByEndpoint.size > 0) {
    const fetchedEndpoints = await Promise.all(
      [...pendingByEndpoint.entries()].map(
        /** Fetch fresh owner detail for each unverified endpoint concurrently. */
        async ([endpointId, entries]) => ({
          endpointId,
          entries,
          current: await fetchEndpoint(endpointId),
        }),
      ),
    );
    if (stale()) return false;
    for (const { endpointId, entries, current } of fetchedEndpoints) {
      const liveEndpoint = endpoints.find(/** Match this endpoint in the current render snapshot. */ (endpoint) => endpoint.id === endpointId);
      applyEndpointDetail(current, save, entries.map(/** Pair each unverified model with its current live snapshot if present. */ (entry) => ({
        modelId: entry.modelId,
        liveModel: liveEndpoint?.models.find(/** Match the model in the live snapshot. */ (model) => model.modelId === entry.modelId),
        extraPreviousAliases: [...entry.previousAliases],
        requirePresent: true,
      })));
    }
  }
  if (stale()) return false;
  if (save.rekeyed) throw new Error("Model variant updated. Review the refreshed selection and retry launch.");
  return true;
}
