import type { QueryClient, QueryKey } from "@tanstack/react-query";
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

/** Keep a prefix whose renamed alias is still missing so the next launch reads it again. */
function rememberUnresolvedPrefix(
  target: Map<string, Set<string>>,
  prefix: string,
  alias: string,
  lists: readonly (readonly ModelEndpoint[] | undefined)[],
) {
  for (const list of lists) {
    for (const endpoint of list ?? []) {
      if (endpointPrefix(endpoint.id) !== prefix) continue;
      const aliases = target.get(endpoint.id) ?? new Set<string>();
      aliases.add(alias);
      target.set(endpoint.id, aliases);
    }
  }
}

/** Drop a remembered alias once a current snapshot lists it, and keep every other one. */
function dropConfirmedPrefixAliases(
  target: Map<string, Set<string>>,
  snapshots: readonly (readonly ModelEndpoint[])[],
) {
  const listed = snapshots.flat();
  for (const [endpointId, aliases] of target) {
    const prefix = endpointPrefix(endpointId);
    for (const alias of aliases) {
      if (hasVerifiedAliasForPrefix(listed, prefix, alias)) aliases.delete(alias);
    }
    if (aliases.size === 0) target.delete(endpointId);
  }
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
        launchModelKeys.add(`${endpoint.id}:${model.modelId}`);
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

interface LaunchReadOutcome {
  readonly endpointId: string;
  readonly entries: readonly SupersededStudioRefresh[];
  readonly current: ModelEndpoint | null;
  readonly error: unknown;
}

/** Return once every needed alias is confirmed and every selected model has settled, or when all reads have. */
function settleLaunchReads(
  reads: readonly { direct: boolean; promise: Promise<LaunchReadOutcome> }[],
  needed: ReadonlySet<string>,
  matchedAliases: (outcome: LaunchReadOutcome) => readonly string[],
): Promise<LaunchReadOutcome[]> {
  const settled: LaunchReadOutcome[] = [];
  return new Promise(/** Watch each read and release when every needed alias is confirmed or every read has settled. */ (resolve, reject) => {
    let remaining = reads.length;
    let pendingDirect = reads.filter(/** Count selected-model reads that must finish. */ (read) => read.direct).length;
    const seen = new Set<string>();
    if (remaining === 0) {
      resolve(settled);
      return;
    }
    /** True when every alias this launch still needs has been seen on a non-revoked read. */
    const covered = () => {
      for (const alias of needed) if (!seen.has(alias)) return false;
      return true;
    };
    for (const read of reads) {
      read.promise.then(
        /** Keep the outcome, and release once every needed alias is confirmed or every read has settled. */ (outcome) => {
          settled.push(outcome);
          remaining -= 1;
          if (read.direct) pendingDirect -= 1;
          for (const alias of matchedAliases(outcome)) seen.add(alias);
          if ((covered() && pendingDirect === 0) || remaining === 0) resolve(settled);
        },
        reject,
      );
    }
  });
}

/** Reuse the awaited endpoint list when its query is active, settled, and uninvalidated. */
export function freshStudioEndpoints(
  queryClient: QueryClient,
  queryKey: QueryKey,
  reconcile: (rows: readonly ModelEndpoint[]) => readonly ModelEndpoint[],
): readonly ModelEndpoint[] | undefined {
  const query = queryClient.getQueryCache().find<readonly ModelEndpoint[]>({
    queryKey,
    exact: true,
  });
  return query?.isActive()
    && query.state.status === "success"
    && query.state.fetchStatus === "idle"
    && !query.state.isInvalidated
    && query.state.data
    ? reconcile(query.state.data)
    : undefined;
}

/** Apply one verified owner-detail snapshot to handoff state, launch tracking, and matching picks. */
export function applyStudioEndpointDetail(options: {
  readonly current: ModelEndpoint;
  readonly save: StudioSave | null;
  readonly modelsToReconcile: readonly ReconcileModelSpec[];
  readonly endpoints: readonly ModelEndpoint[] | undefined;
  readonly unverifiedStudioModels: Map<string, SupersededStudioRefresh>;
  readonly rememberAlias: (endpoint: ModelEndpoint, previous: EndpointModel) => void;
  readonly rekeyAliases: (aliases: ReadonlyMap<string, string>) => boolean;
}): void {
  const {
    current,
    save,
    modelsToReconcile,
    endpoints,
    unverifiedStudioModels,
    rememberAlias,
    rekeyAliases,
  } = options;
  if (current.revokedAt) throw new Error("The Studio endpoint was revoked.");
  if (save) save.endpoints.set(current.id, current);
  const previous = endpoints?.find(/** Match this endpoint in the current render snapshot. */ (endpoint) => endpoint.id === current.id);
  const aliases = new Map<string, string>();
  for (const model of previous?.models ?? []) {
    const next = current.models.find(/** Match model in fresh owner detail. */ (candidate) => candidate.modelId === model.modelId);
    if (next && next.gatewayAlias !== model.gatewayAlias) aliases.set(model.gatewayAlias, next.gatewayAlias);
  }
  for (const { modelId, liveModel, extraPreviousAliases, requirePresent } of modelsToReconcile) {
    const next = current.models.find(/** Match reconciled model in fresh owner detail. */ (candidate) => candidate.modelId === modelId);
    const modelKey = `${current.id}:${modelId}`;
    if (!next) {
      if (requirePresent) {
        throw new Error("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
      }
      if (liveModel) recordUnverifiedStudioModel(unverifiedStudioModels, current.id, liveModel);
      continue;
    }
    if (save) save.verifiedModels.add(modelKey);
    unverifiedStudioModels.delete(modelKey);
    if (liveModel) rememberAlias(current, liveModel);
    const previousAliases = liveModel ? [liveModel.gatewayAlias, ...extraPreviousAliases] : extraPreviousAliases;
    for (const previousAlias of previousAliases) {
      if (previousAlias !== next.gatewayAlias) aliases.set(previousAlias, next.gatewayAlias);
    }
  }
  if (!aliases.size) return;
  if (rekeyAliases(aliases) && save) save.rekeyed = true;
}

/** Reconcile one model's alias after a Studio action while tracking pending and stale refreshes. */
export async function refreshStudioEndpointSettings(options: {
  readonly endpointId: string;
  readonly selectedModel: EndpointModel;
  readonly extraPreviousAliases?: readonly string[];
  readonly endpoints: readonly ModelEndpoint[] | undefined;
  readonly isMounted: () => boolean;
  readonly isSelectionStale: () => boolean;
  readonly freshRestEndpoints: () => readonly ModelEndpoint[] | undefined;
  readonly fetchEndpoint: (endpointId: string) => Promise<ModelEndpoint>;
  readonly studioSave: { current: StudioSave | null };
  readonly pendingStudioRefreshes: Set<PendingStudioRefresh>;
  readonly unverifiedStudioModels: Map<string, SupersededStudioRefresh>;
  readonly applyEndpointDetail: (
    current: ModelEndpoint,
    save: StudioSave | null,
    modelsToReconcile: readonly ReconcileModelSpec[],
  ) => void;
}): Promise<void> {
  const {
    endpointId,
    selectedModel,
    extraPreviousAliases = [],
    endpoints,
    isMounted,
    isSelectionStale,
    freshRestEndpoints,
    fetchEndpoint,
    studioSave,
    pendingStudioRefreshes,
    unverifiedStudioModels,
    applyEndpointDetail,
  } = options;
  /** Run one owner-detail read and reconcile it when still on the originating selection. */
  const execute = async () => {
    if (!endpoints?.some((endpoint) => endpoint.id === endpointId)) return;
    /** True when the caller unmounted or switched away from this save's selection. */
    const staleForSelection = () => !isMounted() || isSelectionStale();
    // Zero can still have the old display when the load finishes.
    let current: ModelEndpoint;
    try {
      current = freshRestEndpoints()?.find((endpoint) => endpoint.id === endpointId)
        ?? await fetchEndpoint(endpointId);
    } catch (detailError) {
      if (staleForSelection()) {
        recordSupersededRefresh(studioSave.current, endpointId, selectedModel);
        if (isMounted()) recordUnverifiedStudioModel(unverifiedStudioModels, endpointId, selectedModel);
        return;
      }
      recordUnverifiedStudioModel(unverifiedStudioModels, endpointId, selectedModel);
      recordFailedRefresh(studioSave.current, endpointId, selectedModel, detailError);
      throw detailError;
    }
    if (staleForSelection()) {
      recordSupersededRefresh(studioSave.current, endpointId, selectedModel);
      if (isMounted()) recordUnverifiedStudioModel(unverifiedStudioModels, endpointId, selectedModel);
      return;
    }
    try {
      applyEndpointDetail(current, studioSave.current, [{
        modelId: selectedModel.modelId,
        liveModel: selectedModel,
        extraPreviousAliases,
        requirePresent: Boolean(studioSave.current),
      }]);
    } catch (applyError) {
      recordUnverifiedStudioModel(unverifiedStudioModels, endpointId, selectedModel);
      recordFailedRefresh(studioSave.current, endpointId, selectedModel, applyError);
      throw applyError;
    }
  };
  const tracked = execute().finally(/** Remove this pending refresh before any launch waiter resumes. */ () => {
    pendingStudioRefreshes.delete(pending);
  });
  const pending: PendingStudioRefresh = {
    endpointId,
    modelId: selectedModel.modelId,
    gatewayAlias: selectedModel.gatewayAlias,
    promise: tracked,
  };
  pendingStudioRefreshes.add(pending);
  await tracked;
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
  readonly unresolvedPrefixEndpoints: Map<string, Set<string>>;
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
    unresolvedPrefixEndpoints,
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
  const snapshots = currentRestEndpoints ? [endpoints, currentRestEndpoints] : [endpoints];
  const { usesLaunchStudioModel, unresolvedAliasesForEndpoint, unresolvedAliasesByPrefix } = buildLaunchStudioMatcher(
    launchAliases,
    snapshots,
  );
  dropConfirmedPrefixAliases(unresolvedPrefixEndpoints, snapshots);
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
  for (const endpointId of unresolvedPrefixEndpoints.keys()) {
    if (unresolvedAliasesForEndpoint(endpointId)) unresolvedEndpointsToVerify.add(endpointId);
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
    const candidateEndpoints = currentRestEndpoints ? [...endpoints, ...currentRestEndpoints] : endpoints;
    for (const candidate of candidateEndpoints) {
      if (endpointPrefix(candidate.id) !== prefix) continue;
      if (!pendingByEndpoint.has(candidate.id) && !save.endpoints.has(candidate.id)) {
        pendingByEndpoint.set(candidate.id, []);
      }
    }
  }
  const revokedUnresolvedPrefixes = new Set<string>();
  const prefixOnlyReadErrors = new Map<string, unknown>();
  if (pendingByEndpoint.size > 0) {
    // Review finding shown invalid: a prefix-only failure still waits for the other reads, because
    // the first failure must not refuse a launch a later sibling confirms. A deadline would be a
    // new cap with no measured stall. A selected model's failure rejects immediately, and the
    // launch releases once every alias it still needs has been seen.
    const neededAliases = new Set<string>();
    for (const prefix of unresolvedPrefixesToVerify) {
      for (const alias of unresolvedAliasesByPrefix.get(prefix) ?? []) neededAliases.add(alias);
    }
    const outcomes = await settleLaunchReads(
      [...pendingByEndpoint.entries()].map(/** Read one endpoint, and let a selected model's failure reject at once. */ ([endpointId, entries]) => ({
        direct: entries.length > 0,
        promise: fetchEndpoint(endpointId).then(
          /** Keep a server that answered. */ (current) => ({ endpointId, entries, current, error: null as unknown }),
          /** Store a prefix-only failure, and rethrow a selected model's failure. */ (error: unknown) => {
            if (entries.length > 0) throw error;
            return { endpointId, entries, current: null, error };
          },
        ),
      })),
      neededAliases,
      /** Aliases this non-revoked read lists. A revoked prefix-only read confirms nothing. */ (outcome) => {
        if (!outcome.current || (outcome.entries.length === 0 && outcome.current.revokedAt)) return [];
        const aliases = unresolvedAliasesByPrefix.get(endpointPrefix(outcome.endpointId));
        if (!aliases) return [];
        return outcome.current.models.flatMap(/** Keep aliases this launch still needs. */ (model) => (
          aliases.has(model.gatewayAlias) ? [model.gatewayAlias] : []
        ));
      },
    );
    const fetchedEndpoints = [];
    for (const outcome of outcomes) {
      const current = outcome.current;
      if (!current) {
        prefixOnlyReadErrors.set(endpointPrefix(outcome.endpointId), outcome.error);
        continue;
      }
      fetchedEndpoints.push({ endpointId: outcome.endpointId, entries: outcome.entries, current });
    }
    if (stale()) return false;
    for (const { endpointId, entries, current } of fetchedEndpoints) {
      // A sibling fetched only for the prefix must not abort a launch another server confirms.
      if (entries.length === 0 && current.revokedAt) {
        revokedUnresolvedPrefixes.add(endpointPrefix(endpointId));
        continue;
      }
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
        rememberUnresolvedPrefix(unresolvedPrefixEndpoints, prefix, alias, [endpoints, currentRestEndpoints]);
        if (revokedUnresolvedPrefixes.has(prefix)) {
          throw new Error("The Studio endpoint was revoked.");
        }
        const readError = prefixOnlyReadErrors.get(prefix);
        // Review finding shown invalid: no successful read contained the alias, so the stored
        // prefix-only failure is the refusal. A sibling that answered without the alias is not
        // a confirmation, and a later prefix-only failure is the error kept for that prefix.
        if (readError) throw readError;
        throw new Error("The Studio model is no longer available on this endpoint. Review the selection and retry launch.");
      }
    }
  }
  if (stale()) return false;
  if (save.rekeyed) throw new Error("Model variant updated. Review the refreshed selection and retry launch.");
  return true;
}
