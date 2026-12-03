import type { EndpointModel, ModelEndpoint, RunTargetSelection } from "@/contracts";
import { isSelfHostedAlias } from "@/lib/self-hosted";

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

/** Check whether any verified endpoint sharing *prefix* contains *alias*. */
function hasVerifiedAliasForPrefix(
  verifiedEndpoints: Iterable<ModelEndpoint>,
  prefix: string,
  alias: string,
): boolean {
  for (const endpoint of verifiedEndpoints) {
    if (endpointPrefix(endpoint.id) !== prefix) continue;
    if (endpoint.models.some(/** Match model alias on verified endpoint detail. */ (model) => model.gatewayAlias === alias)) {
      return true;
    }
  }
  return false;
}

/** Build direct model and unresolved-alias matchers for the captured launch targets and judge. */
function buildLaunchStudioMatcher(
  launchAliases: ReadonlySet<string>,
  endpointSnapshots: readonly (readonly ModelEndpoint[])[],
) {
  const launchModelKeys = new Set<string>();
  const unresolvedAliasesByPrefix = new Map<string, Set<string>>();
  for (const alias of launchAliases) {
    let matched = false;
    for (const snapshot of endpointSnapshots) {
      for (const endpoint of snapshot) {
        const model = endpoint.models.find(/** Match any self-hosted alias already present in the snapshot. */ (candidate) => candidate.gatewayAlias === alias);
        if (!model) continue;
        matched = true;
        if (model.loadOptions) launchModelKeys.add(`${endpoint.id}:${model.modelId}`);
      }
    }
    // A roster or judge catalog can expose a renamed Studio alias before the endpoint feed catches up.
    if (!matched && isSelfHostedAlias(alias)) {
      const prefix = alias.slice(3, 11);
      const set = unresolvedAliasesByPrefix.get(prefix) ?? new Set<string>();
      set.add(alias);
      unresolvedAliasesByPrefix.set(prefix, set);
    }
  }
  /** True when a Studio refresh entry directly targets a model used by this launch. */
  const usesLaunchStudioModel = (
    endpointId: string,
    modelId: string,
    aliases: Iterable<string>,
  ): boolean => {
    if (launchModelKeys.has(`${endpointId}:${modelId}`)) return true;
    for (const alias of aliases) {
      if (launchAliases.has(alias)) return true;
    }
    return false;
  };
  /** Return unresolved self-hosted launch aliases whose 8-hex prefix matches *endpointId*. */
  const unresolvedAliasesForEndpoint = (endpointId: string): ReadonlySet<string> | undefined =>
    unresolvedAliasesByPrefix.get(endpointPrefix(endpointId));
  return { usesLaunchStudioModel, unresolvedAliasesForEndpoint, unresolvedAliasesByPrefix };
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
  const { usesLaunchStudioModel, unresolvedAliasesForEndpoint, unresolvedAliasesByPrefix } = buildLaunchStudioMatcher(
    launchAliases,
    currentRestEndpoints ? [endpoints, currentRestEndpoints] : [endpoints],
  );
  await saveModelSettings(launchAliasGroups);
  const unresolvedEndpointsToVerify = new Set<string>();
  for (;;) {
    const directPending: PendingStudioRefresh[] = [];
    const unresolvedPending: PendingStudioRefresh[] = [];
    for (const entry of pendingStudioRefreshes) {
      if (usesLaunchStudioModel(entry.endpointId, entry.modelId, [entry.gatewayAlias])) {
        directPending.push(entry);
      } else if (unresolvedAliasesForEndpoint(entry.endpointId)) {
        unresolvedPending.push(entry);
        unresolvedEndpointsToVerify.add(entry.endpointId);
      }
    }
    if (directPending.length === 0 && unresolvedPending.length === 0) break;
    await Promise.all([
      ...directPending.map(/** Propagate any rejection from a directly matched pending refresh. */ (entry) => entry.promise),
      ...(unresolvedPending.length > 0
        ? [Promise.allSettled(unresolvedPending.map(/** Wait for endpoint-wide pending refreshes without letting an unrelated sibling reject launch. */ (entry) => entry.promise))]
        : []),
    ]);
  }
  if (stale()) return false;
  for (const [key, failure] of save.failedRefreshes) {
    if (save.verifiedModels.has(key)) continue;
    if (usesLaunchStudioModel(failure.endpointId, failure.modelId, failure.previousAliases)) {
      throw failure.error;
    }
    if (unresolvedAliasesForEndpoint(failure.endpointId)) {
      unresolvedEndpointsToVerify.add(failure.endpointId);
    }
  }
  const mergedPending = new Map<string, SupersededStudioRefresh>();
  for (const source of [save.superseded, unverifiedStudioModels]) {
    for (const [key, entry] of source) {
      if (save.verifiedModels.has(key)) continue;
      if (usesLaunchStudioModel(entry.endpointId, entry.modelId, entry.previousAliases)) {
        const existing = mergedPending.get(key)
          ?? { endpointId: entry.endpointId, modelId: entry.modelId, previousAliases: new Set<string>() };
        for (const alias of entry.previousAliases) existing.previousAliases.add(alias);
        mergedPending.set(key, existing);
      } else if (unresolvedAliasesForEndpoint(entry.endpointId)) {
        unresolvedEndpointsToVerify.add(entry.endpointId);
      }
    }
  }
  const pendingByEndpoint = new Map<string, SupersededStudioRefresh[]>();
  for (const entry of mergedPending.values()) {
    const list = pendingByEndpoint.get(entry.endpointId) ?? [];
    list.push(entry);
    pendingByEndpoint.set(entry.endpointId, list);
  }
  const unresolvedPrefixesToVerify = new Set<string>();
  for (const endpointId of unresolvedEndpointsToVerify) {
    const prefix = endpointPrefix(endpointId);
    const unresolvedAliases = unresolvedAliasesByPrefix.get(prefix);
    if (!unresolvedAliases) continue;
    const allVerified = [...unresolvedAliases].every(
      /** Check whether an already-verified endpoint for this prefix contains *alias*. */
      (alias) => hasVerifiedAliasForPrefix(save.endpoints.values(), prefix, alias),
    );
    if (allVerified) continue;
    unresolvedPrefixesToVerify.add(prefix);
    if (!pendingByEndpoint.has(endpointId)) pendingByEndpoint.set(endpointId, []);
    // Prefix collisions can span multiple endpoints; inspect every candidate sharing this prefix.
    for (const candidate of endpoints) {
      if (endpointPrefix(candidate.id) !== prefix) continue;
      if (!pendingByEndpoint.has(candidate.id) && !save.endpoints.has(candidate.id)) {
        pendingByEndpoint.set(candidate.id, []);
      }
    }
  }
  const revokedUnresolvedPrefixes = new Set<string>();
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
      const unresolvedAliases = unresolvedAliasesForEndpoint(endpointId);
      const reconcileSpecs: ReconcileModelSpec[] = entries.map(/** Pair each directly matched unverified model with its live snapshot if present. */ (entry) => ({
        modelId: entry.modelId,
        liveModel: liveEndpoint?.models.find(/** Match the model in the live snapshot. */ (model) => model.modelId === entry.modelId),
        extraPreviousAliases: [...entry.previousAliases],
        requirePresent: true,
      }));
      if (unresolvedAliases) {
        const coveredModelIds = new Set(entries.map(/** Track directly matched model ids already scheduled for reconciliation. */ (entry) => entry.modelId));
        for (const model of current.models) {
          if (!unresolvedAliases.has(model.gatewayAlias) || coveredModelIds.has(model.modelId)) continue;
          reconcileSpecs.push({
            modelId: model.modelId,
            liveModel: liveEndpoint?.models.find(/** Match the renamed model in the live snapshot if present. */ (candidate) => candidate.modelId === model.modelId),
            extraPreviousAliases: [],
            requirePresent: true,
          });
        }
      }
      if (reconcileSpecs.length === 0 && current.revokedAt) {
        revokedUnresolvedPrefixes.add(endpointPrefix(endpointId));
        continue;
      }
      applyEndpointDetail(current, save, reconcileSpecs);
    }
  }
  for (const prefix of unresolvedPrefixesToVerify) {
    const unresolvedAliases = unresolvedAliasesByPrefix.get(prefix);
    if (!unresolvedAliases) continue;
    for (const alias of unresolvedAliases) {
      if (!hasVerifiedAliasForPrefix(save.endpoints.values(), prefix, alias)) {
        if (revokedUnresolvedPrefixes.has(prefix)) {
          throw new Error("The Studio endpoint was revoked.");
        }
        throw new Error("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
      }
    }
  }
  if (stale()) return false;
  if (save.rekeyed) throw new Error("Model variant updated. Review the refreshed selection and retry launch.");
  return true;
}
