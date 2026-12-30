"use client";

import { hashKey, notifyManager, partialMatchKey, type Query, type QueryCacheNotifyEvent, type QueryClient, type QueryKey, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

import { accessFailure } from "./benchmark-query";
import { useZeroReadRevokedAt } from "./zero-reads";

/** Output of `useZeroRevocationGate` controlling cached-REST visibility after Zero revocation. */
export interface ZeroRevocationGate {
  /** True while pre-revocation REST cache is resetting or after a 401/403/404 access refusal. */
  readonly maskCachedData: boolean;
  /** True while Zero is revoked and the fresh post-revocation REST check has not settled yet. */
  readonly awaitingFreshRest: boolean;
  /** Latest explicit 401/403/404 refusal on this exact query key, surviving cache resets until REST succeeds. */
  readonly refusalError: unknown;
}

interface PendingReset {
  readonly revokedAt: number;
  readonly settled: Promise<void>;
  readonly done: Promise<void>;
}

// Review finding (answers outlive their queries) shown invalid: a collected refusal must still hide
// the scope's older pages, and dropping a collected success would revive an older refusal.
/** A client's REST answers since its first refusal, oldest first by query hash, each with its refusal (none for a success). */
type Answers = Map<string, { readonly queryKey: QueryKey; readonly refusal: unknown }>;

const clearedRevocationByClient = new WeakMap<QueryClient, Map<string, number>>();
const pendingResetByClient = new WeakMap<QueryClient, Map<string, PendingReset>>();
const answersByClient = new WeakMap<QueryClient, Answers>();
const keyListenersByClient = new WeakMap<QueryClient, Map<string, Set<() => void>>>();
/** Keys whose new refusal awaits its own `notifyManager` batch so child hooks do not tear ahead of parent `useQuery`. */
const pendingRefusalNotifyByClient = new WeakMap<QueryClient, Map<string, object>>();
const zeroAnsweredByClient = new WeakMap<QueryClient, Map<string, number>>();
const activeZeroReadersByClient = new WeakMap<QueryClient, Map<string, number>>();
/** The refusal each query holds until a REST read of its own is answered. */
const refusalByQuery = new WeakMap<object, unknown>();

/** Return the map of query hashes to active refusal-flush tokens not yet flushed on *client*. */
function pendingRefusalNotifyOf(client: QueryClient): Map<string, object> {
  let pending = pendingRefusalNotifyByClient.get(client);
  if (!pending) {
    pending = new Map();
    pendingRefusalNotifyByClient.set(client, pending);
  }
  return pending;
}

/** Wake only hooks waiting on *queryHash*. */
function notifyRefusalListeners(client: QueryClient, queryHash: string): void {
  const exact = keyListenersByClient.get(client)?.get(queryHash);
  if (exact) {
    for (const wake of [...exact]) wake();
  }
}

/** Register *wake* on *client*'s single refusal subscriber for *keyHash*, returning cleanup. */
function subscribeRefusal(client: QueryClient, keyHash: string, wake: () => void): () => void {
  answersOf(client);
  let byKey = keyListenersByClient.get(client);
  if (!byKey) {
    byKey = new Map();
    keyListenersByClient.set(client, byKey);
  }
  let listeners = byKey.get(keyHash);
  if (!listeners) {
    listeners = new Set();
    byKey.set(keyHash, listeners);
  }
  listeners.add(wake);
  return /** Unregister this exact-key refusal listener and drop empty buckets. */ () => {
    listeners.delete(wake);
    if (listeners.size === 0) byKey.delete(keyHash);
  };
}

/** Increment the active Zero-authoritative reader count for `(client, keyHash)` and return cleanup. */
function retainActiveZeroReader(client: QueryClient, keyHash: string): () => void {
  let counts = activeZeroReadersByClient.get(client);
  if (!counts) {
    counts = new Map();
    activeZeroReadersByClient.set(client, counts);
  }
  counts.set(keyHash, (counts.get(keyHash) ?? 0) + 1);
  return /** Decrement the active Zero-authoritative reader count on unmount or fallback. */ () => {
    const next = (counts.get(keyHash) ?? 1) - 1;
    if (next <= 0) counts.delete(keyHash);
    else counts.set(keyHash, next);
  };
}

/** Return true while at least one mounted reader displays Zero as authoritative for `(client, keyHash)`. */
function hasActiveZeroReader(client: QueryClient, keyHash: string): boolean {
  return (activeZeroReadersByClient.get(client)?.get(keyHash) ?? 0) > 0;
}

/** Record a newer boundary timestamp when Zero answers *keyHash* after any prior cleared fallback. */
function markZeroFeedAnswered(client: QueryClient, keyHash: string): void {
  let byKey = zeroAnsweredByClient.get(client);
  if (!byKey) {
    byKey = new Map();
    zeroAnsweredByClient.set(client, byKey);
  }
  const previous = byKey.get(keyHash);
  const cleared = getClearedRevocation(client, keyHash);
  if (previous === undefined || (cleared !== undefined && cleared >= previous)) {
    const next = Math.max(Date.now(), (cleared ?? 0) + 1);
    byKey.set(keyHash, next);
  }
}

/** Return the prior-Zero timestamp for *keyHash*, if Zero has answered since the last fallback. */
function zeroFeedAnsweredAt(client: QueryClient, keyHash: string): number | undefined {
  return zeroAnsweredByClient.get(client)?.get(keyHash);
}

/** Clear *queryKey*'s prior-Zero marker once an in-mount disconnect reset has already taken over. */
export function clearZeroFeedAnswered(client: QueryClient, queryKey: QueryKey): void {
  zeroAnsweredByClient.get(client)?.delete(hashKey(queryKey));
}

/** Return the newest revocation timestamp already cleared for `(client, keyHash)`. */
function getClearedRevocation(client: QueryClient, keyHash: string): number | undefined {
  return clearedRevocationByClient.get(client)?.get(keyHash);
}

/** Return the next strictly-greater boundary above any previously cleared revocation for `(client, queryKey)`. */
export function nextRevocationBoundary(client: QueryClient, queryKey: QueryKey): number {
  const cleared = getClearedRevocation(client, hashKey(queryKey)) ?? 0;
  return Math.max(Date.now(), cleared + 1);
}

/** Record *revokedAt* as cleared for `(client, keyHash)` so remounts keep newer REST rows. */
function recordClearedRevocation(client: QueryClient, keyHash: string, revokedAt: number): void {
  let byKey = clearedRevocationByClient.get(client);
  if (!byKey) {
    byKey = new Map();
    clearedRevocationByClient.set(client, byKey);
  }
  const previous = byKey.get(keyHash);
  if (previous === undefined || revokedAt > previous) {
    byKey.set(keyHash, revokedAt);
  }
}

/** Make *query* the newest of *answers*, as refused when it carries a *refusal*. */
function recordAnswer(answers: Answers, query: Query, refusal?: unknown): void {
  if (refusal === undefined) {
    refusalByQuery.delete(query);
    // With no refusal on record there is none for this answer to lift.
    if (answers.size === 0) return;
  } else {
    // Later updates of a query still carry the error it already recorded.
    if (refusalByQuery.get(query) === refusal) return;
    refusalByQuery.set(query, refusal);
  }
  answers.delete(query.queryHash);
  answers.set(query.queryHash, { queryKey: query.queryKey, refusal });
}

/** Whether a cache update is a server's own success; `setQueryData` marks its write `manual`. */
function isRestSuccess(event: Extract<QueryCacheNotifyEvent, { type: "updated" }>): boolean {
  return event.action.type === "success" && !event.action.manual;
}

// Review findings (cached successes skipped; subscribed in a render) shown invalid: the app shell's
// `BenchmarkSession` records from the client's first mount, so no refusal and success come earlier,
// and it installs this same listener, once for the client's life.
/** *client*'s answers, recorded from the first call for as long as the client lives. */
function answersOf(client: QueryClient): Answers {
  const known = answersByClient.get(client);
  if (known) return known;
  const answers: Answers = new Map();
  answersByClient.set(client, answers);
  const cache = client.getQueryCache();
  for (const query of cache.getAll()) {
    if (accessFailure(query.state.error)) recordAnswer(answers, query, query.state.error);
  }
  cache.subscribe(/** Record each refusal and each REST success. */ (event) => {
    if (event.type !== "updated") return;
    const { error } = event.query.state;
    const keyHash = event.query.queryHash;
    if (accessFailure(error)) {
      const hadRefusal = answers.get(keyHash)?.refusal !== undefined;
      recordAnswer(answers, event.query, error);
      const token = !hadRefusal ? {} : undefined;
      if (token) pendingRefusalNotifyOf(client).set(keyHash, token);
      notifyManager.schedule(() => {
        const pending = pendingRefusalNotifyByClient.get(client);
        if (token) {
          if (pending?.get(keyHash) !== token) return;
          pending.delete(keyHash);
        } else if (pending?.has(keyHash)) {
          return;
        }
        notifyRefusalListeners(client, keyHash);
      });
    } else if (isRestSuccess(event)) {
      // Preserve the Zero fallback marker if a pre-Zero REST request finishes while Zero is authoritative.
      if (!hasActiveZeroReader(client, keyHash)) {
        zeroAnsweredByClient.get(client)?.delete(keyHash);
      }
      pendingRefusalNotifyByClient.get(client)?.delete(keyHash);
      recordAnswer(answers, event.query);
      notifyRefusalListeners(client, keyHash);
    }
  });
  return answers;
}

/** Record *client*'s refusals from now on, so a 401/403/404 outlives a later 503 or cache write. */
export function observeQueryCacheRefusals(client: QueryClient): void {
  answersOf(client);
}

/** Apply a denied write to its exact read, optionally recording an absent key without creating a Query. */
export function recordWriteRefusal(
  client: QueryClient,
  queryKey: QueryKey,
  error: Error,
  options?: { readonly persistWhenAbsent?: boolean },
): void {
  if (!accessFailure(error)) return;
  const filters = { queryKey, exact: true };
  const cached = client.getQueryCache().find(filters);
  if (!cached && !options?.persistWhenAbsent) return;
  const answers = answersOf(client);
  if (cached) {
    void client.cancelQueries(filters);
    cached.setState({ data: undefined, dataUpdatedAt: 0, status: "error", error });
    return;
  }
  const keyHash = hashKey(queryKey);
  pendingRefusalNotifyByClient.get(client)?.delete(keyHash);
  answers.delete(keyHash);
  answers.set(keyHash, { queryKey, refusal: error });
  notifyRefusalListeners(client, keyHash);
}

/** Subscribe to the newest explicit 401/403/404 refusal on *queryKey* until a REST success lifts it. */
export function useKeyRefusal(queryKey: QueryKey, enabled = true): unknown {
  const queryClient = useQueryClient();
  const keyHash = hashKey(queryKey);
  const subscribe = useCallback(
    (onStoreChange: () => void) => (enabled ? subscribeRefusal(queryClient, keyHash, onStoreChange) : () => {}),
    [enabled, keyHash, queryClient],
  );
  const snapshot = () => {
    if (!enabled || pendingRefusalNotifyByClient.get(queryClient)?.has(keyHash)) return undefined;
    return keyRefusal(queryClient, queryKey);
  };
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

/** Record the active QueryClient's refusals once a reader of them mounts. */
export function useObserveQueryRefusals(): void {
  const queryClient = useQueryClient();
  useEffect(/** Start recording this client's refusals. */ () => observeQueryCacheRefusals(queryClient), [queryClient]);
}

/** Return the newest explicit 401/403/404 refusal on *queryKey* until a REST success lifts it, even across cache resets. */
export function keyRefusal(client: QueryClient, queryKey: QueryKey): unknown {
  const keyHash = hashKey(queryKey);
  const answers = answersByClient.get(client);
  if (!answers) {
    const cached = client.getQueryCache().get(keyHash);
    return cached && isQueryAccessRefused(cached) ? refusalByQuery.get(cached) ?? cached.state.error : undefined;
  }
  return answers.get(keyHash)?.refusal;
}

/** Return true when *queryKey*'s newest REST answer was a 401/403/404 refusal, even across cache resets. */
export function isKeyAccessRefused(client: QueryClient, queryKey: QueryKey): boolean {
  return keyRefusal(client, queryKey) !== undefined;
}

/** Return true when *cachedQuery* was refused with 401/403/404 and no REST read of it has succeeded since. */
export function isQueryAccessRefused(
  cachedQuery: { readonly state: { readonly status: string; readonly error: unknown } } | undefined,
): boolean {
  if (!cachedQuery) return false;
  return refusalByQuery.has(cachedQuery) || (cachedQuery.state.status === "error" && accessFailure(cachedQuery.state.error));
}

// Review finding (partial matching widens other callers) shown invalid: a scope given by `queryKey`
// always matched this way, and the hook's other callers pass only strings and numbers.
/** Match the keys under *scopeKey*, whose last part may name only some of a key's dimensions. */
function inScope(scopeKey: QueryKey) {
  return /** Whether *candidate* is in the scope. */ (candidate: readonly unknown[]) => partialMatchKey(candidate, scopeKey);
}

/** A cache scope: every key under `queryKey`, or every key `predicate` accepts. */
type Scope =
  | { readonly queryKey: QueryKey; readonly predicate?: undefined }
  | { readonly queryKey?: undefined; readonly predicate: (queryKey: readonly unknown[]) => boolean };

/** The refusal *scope*'s newest REST answer carries while something of it is still cached, else undefined. */
export function scopeRefusal(client: QueryClient, scope: Scope): unknown {
  const matches = scope.queryKey ? inScope(scope.queryKey) : scope.predicate;
  let refusal: unknown;
  for (const answer of answersOf(client).values()) {
    if (matches(answer.queryKey)) refusal = answer.refusal;
  }
  return refusal !== undefined && client.getQueryCache().getAll().some(/** Rows or a refusal the scope still holds. */ (query) =>
    matches(query.queryKey) && (query.state.data !== undefined || isQueryAccessRefused(query))) ? refusal : undefined;
}

/** Return true when *scope*'s newest REST answer is a refusal and something of it is still cached. */
export function isQueryScopeAccessRefused(client: QueryClient, scope: Scope): boolean {
  return scopeRefusal(client, scope) !== undefined;
}

/** Mask cached query data in place when *queryKey* currently or persistently holds a 401/403/404 refusal. */
export function maskRefusedQueryResult<
  T extends { readonly data: unknown; readonly error: unknown; readonly isPlaceholderData: boolean },
>(client: QueryClient, queryKey: QueryKey, result: T): T {
  const cached = client.getQueryCache().find({ queryKey, exact: true });
  if (!accessFailure(result.error) && !isQueryAccessRefused(cached)) {
    return result;
  }
  return { ...result, data: undefined, isPlaceholderData: false };
}

// Review finding (a leaderboard's late sibling read lifts its refusal) shown invalid: a scope's older key
// loses its one reader, which cancels its read. Task QA, mounted while hidden, keeps a custom list's
// read; `BenchmarkSession` cancels that at the refusal. Fencing would hide cached siblings after access returns.
/** Subscribe to scope refusals; optionally fence sibling data generations and cancel their in-flight reads. */
export function useQueryScopeAccessRefused(
  scopeKey: QueryKey,
  predicate?: (candidate: readonly unknown[]) => boolean,
  fenceCachedRows = false,
): boolean {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const scopeHash = hashKey(scopeKey);
  const [, setTick] = useState(0);
  const matches = predicate ?? inScope(scopeKey);
  const refused = isQueryScopeAccessRefused(queryClient, { predicate: matches });
  useEffect(/** Re-render when any query in this scope updates refusal/success state or leaves the cache. */ () => {
    return queryClient.getQueryCache().subscribe(/** Recompute scope refusal on matching cache updates or removals. */ (event) => {
      if (event.type === "removed") {
        if (matches(event.query.queryKey)) {
          setTick(/** Re-render when a matching query leaves the cache. */ (n) => n + 1);
        }
        return;
      }
      if (event.type !== "updated") return;
      if (!matches(event.query.queryKey)) return;
      const isRefusal = accessFailure(event.query.state.error);
      if (fenceCachedRows && isRefusal && event.action.type === "error") {
        for (const sibling of queryClient.getQueryCache().findAll({
          predicate: /** Fence only sibling queries in this authorization scope. */ (query) =>
            query !== event.query && matches(query.queryKey),
        })) {
          refusalByQuery.set(sibling, event.query.state.error);
        }
        // Cancel synchronously before another promise can publish a pre-refusal response as a newer success.
        void queryClient.cancelQueries({
          predicate: /** Cancel only sibling reads already in flight at this refusal. */ (query) =>
            query !== event.query && matches(query.queryKey) && query.state.fetchStatus === "fetching",
        });
      }
      if (isRefusal || isRestSuccess(event)) {
        setTick(/** Re-render to reflect updated scope refusal state. */ (n) => n + 1);
      }
    });
    // `scopeHash` tracks `scopeKey` by value so inline prefix arrays and predicates do not resubscribe every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queryClient, scopeHash, fenceCachedRows]);
  return refused;
}

/** Optional wider cache scope cleared together on revocation (e.g. every offset of a paginated benchmark). */
export interface ZeroRevocationResetScope {
  /** Stable key identifying this reset scope so one sweep covers every sibling page. */
  readonly scopeKey: QueryKey;
  /** Predicate matching every cached query key belonging to this scope. */
  readonly match: (queryKey: QueryKey) => boolean;
}

/** Cancel, reset in place, and remove every query in *scopeHash* once per `(scopeHash, revokedAt)` boundary. */
function clearRevokedQuery(
  client: QueryClient,
  scopeHash: string,
  revokedAt: number,
  matches: (item: { readonly queryHash: string; readonly queryKey: QueryKey }) => boolean,
): Promise<void> {
  const alreadyCleared = getClearedRevocation(client, scopeHash);
  if (alreadyCleared !== undefined && alreadyCleared >= revokedAt) {
    return Promise.resolve();
  }
  let pending = pendingResetByClient.get(client);
  if (!pending) {
    pending = new Map();
    pendingResetByClient.set(client, pending);
  }
  const existing = pending.get(scopeHash);
  if (existing && existing.revokedAt >= revokedAt) {
    return existing.done;
  }
  const filter = { predicate: matches };
  const prior = existing?.settled ?? Promise.resolve();
  /** Return true while *current* remains the newest sweep for *scopeHash*. */
  const isCurrent = (current: Promise<void>) => pending?.get(scopeHash)?.settled === current;
  const settled: Promise<void> = prior
    .catch(/** Continue serialized revocation sweep even if an earlier sweep rejected. */ () => {})
    .then(/** Cancel pre-revocation fetches unless superseded by a newer boundary. */ () => {
      if (!isCurrent(settled)) return;
      return client.cancelQueries(filter);
    })
    .then(/** Reset matched query state in place so placeholderData drops pre-revocation rows. */ () => {
      if (!isCurrent(settled)) return;
      return client.resetQueries(filter);
    })
    .then(/** Remove old query entries and record this boundary only while still current. */ () => {
      if (!isCurrent(settled)) return;
      client.removeQueries(filter);
      recordClearedRevocation(client, scopeHash, revokedAt);
    })
    .finally(/** Drop the in-flight reset entry once this boundary settles. */ () => {
      if (isCurrent(settled)) {
        pending.delete(scopeHash);
      }
    });
  // Superseded callers wait for the latest boundary's `done` without creating a cycle in `settled`.
  const done: Promise<void> = settled.then(
    /** Follow any superseding sweep so superseded callers also wake up. */ () => {
      const latest = pending?.get(scopeHash);
      if (latest && latest.settled !== settled) {
        return latest.done;
      }
    },
    /** Join a superseding sweep on rejection; propagate only if this boundary is still latest. */ (error: unknown) => {
      const latest = pending?.get(scopeHash);
      if (latest && latest.settled !== settled) {
        return latest.done;
      }
      throw error;
    },
  );
  pending.set(scopeHash, { revokedAt, settled, done });
  return done;
}

/** Return the newest revocation timestamp across the hook-level and provider-level markers. */
function effectiveRevocationTimestamp(
  revokedAt: number | undefined,
  providerRevokedAt: number | undefined,
): number | undefined {
  if (revokedAt !== undefined && providerRevokedAt !== undefined) {
    return Math.max(revokedAt, providerRevokedAt);
  }
  return revokedAt ?? providerRevokedAt;
}

/** Cancel any in-flight pre-revocation REST read and remove cached rows when a revocation starts. */
export function useZeroRevocationReset(
  queryKey: QueryKey,
  revokedAt: number | undefined,
  resetScope?: ZeroRevocationResetScope,
): boolean {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const providerRevokedAt = useZeroReadRevokedAt();
  const keyHash = hashKey(queryKey);
  const scopeHash = resetScope ? hashKey(resetScope.scopeKey) : keyHash;
  const scopeMatch = resetScope?.match;
  const effectiveRevokedAt = effectiveRevocationTimestamp(revokedAt, providerRevokedAt);
  const [, setResetTick] = useState(0);
  const [retryState, setRetryState] = useState<{ readonly boundary: string; readonly attempt: number }>({
    boundary: "",
    attempt: 0,
  });
  const boundaryKey = `${scopeHash}:${effectiveRevokedAt ?? ""}`;
  const retryAttempt = retryState.boundary === boundaryKey ? retryState.attempt : 0;

  const lastClearedAt = getClearedRevocation(queryClient, scopeHash);
  const resetting =
    effectiveRevokedAt !== undefined &&
    (lastClearedAt === undefined || lastClearedAt < effectiveRevokedAt);

  useEffect(/** Cancel in-flight pre-revocation REST fetches and wipe cached rows before enabling REST. */ () => {
    if (effectiveRevokedAt === undefined || !resetting) return;
    let active = true;
    const matches = scopeMatch
      ? /** Match every cached query in this revocation scope. */ (item: { readonly queryKey: QueryKey }) =>
          scopeMatch(item.queryKey)
      : /** Match this exact REST query key. */ (item: { readonly queryHash: string }) =>
          item.queryHash === keyHash;
    void clearRevokedQuery(queryClient, scopeHash, effectiveRevokedAt, matches).then(
      /** Re-render once the revocation cache reset completes. */ () => {
        if (active) setResetTick(/** Advance tick after clearing pre-revocation cache. */ (tick) => tick + 1);
      },
      /** Retry a failed revocation sweep once; after that stay safely closed until remount or a newer boundary. */ () => {
        if (!active) return;
        setRetryState(/** Advance bounded one-shot retry for this revocation boundary. */ (prev) => {
          const current = prev.boundary === boundaryKey ? prev.attempt : 0;
          return current < 1 ? { boundary: boundaryKey, attempt: current + 1 } : prev;
        });
        setResetTick(/** Advance tick after rejection settles so consumers observe updated state. */ (tick) => tick + 1);
      },
    );
    return /** Ignore completion if unmounted or if the revocation boundary moved. */ () => {
      active = false;
    };
    // `scopeMatch` tracks `scopeHash` so callers can pass inline predicates without re-running resets.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keyHash, scopeHash, effectiveRevokedAt, resetting, queryClient, boundaryKey, retryAttempt]);

  return resetting;
}

/** Shared revocation gate for Zero-with-REST-fallback hooks: masks rows during revocation reset
 *  and fails closed across remounts whenever REST refuses access with 401, 403, or 404. */
export function useZeroRevocationGate({
  queryKey,
  revokedAt,
  resetting,
  enabled,
  rest,
}: {
  queryKey: QueryKey;
  revokedAt: number | undefined;
  resetting: boolean;
  enabled: boolean;
  rest: {
    readonly data: unknown;
    readonly error: Error | null;
    readonly isError: boolean;
    readonly isPlaceholderData: boolean;
  };
}): ZeroRevocationGate {
  const queryClient = useQueryClient();
  useObserveQueryRefusals();
  const providerRevokedAt = useZeroReadRevokedAt();
  const effectiveRevokedAt = effectiveRevocationTimestamp(revokedAt, providerRevokedAt);
  const keyHash = hashKey(queryKey);
  const [, setRefusalTick] = useState(0);
  useEffect(/** Re-render when this exact key records or lifts a persistent HTTP refusal. */ () =>
    subscribeRefusal(
      queryClient,
      keyHash,
      /** Advance tick to recompute key refusal state. */ () => setRefusalTick((tick) => tick + 1),
    ),
    [queryClient, keyHash]);
  const cachedQuery = queryClient.getQueryCache().get(keyHash);
  const persistedRefusal = keyRefusal(queryClient, queryKey);
  const refusalError =
    (rest.isError && accessFailure(rest.error) ? rest.error : undefined)
    ?? persistedRefusal
    ?? (!resetting && cachedQuery && isQueryAccessRefused(cachedQuery) ? cachedQuery.state.error : undefined);
  const accessRefused = refusalError !== undefined;
  const hasRealData = rest.data !== undefined && !rest.isPlaceholderData;
  const awaitingFreshRest =
    enabled &&
    (resetting || (effectiveRevokedAt !== undefined && !hasRealData && rest.error === null));
  return {
    maskCachedData: resetting || awaitingFreshRest || accessRefused,
    awaitingFreshRest,
    refusalError,
  };
}

/** Keep a refused read hidden until REST succeeds, rechecking once when its replica answers again. */
export function useZeroRestQuery<Data>(
  query: {
    queryKey: QueryKey;
    queryFn: (context: { signal: AbortSignal }) => Promise<Data>;
    staleTime?: number;
    refetchOnWindowFocus?: boolean;
  },
  { enabled, fromZero, fallback, revokedAt }: {
    enabled: boolean;
    fromZero: boolean;
    fallback: boolean;
    revokedAt?: number;
  },
) {
  const client = useQueryClient();
  const refused = enabled && isKeyAccessRefused(client, query.queryKey);
  const boundary = enabled ? revokedAt : undefined;
  const resetting = useZeroRevocationReset(query.queryKey, boundary);
  const viaRest = enabled && (refused || fallback);
  const rest = useQuery({
    ...query,
    enabled: viaRest && !resetting,
    ...(refused || boundary !== undefined ? { staleTime: 0 } : {}),
  });
  const gate = useZeroRevocationGate({ queryKey: query.queryKey, revokedAt: boundary, resetting, enabled: viaRest, rest });
  const key = hashKey(query.queryKey);
  const waitingForZero = useRef<string | undefined>(undefined);
  const { refetch } = rest;
  useEffect(/** A mounted, already enabled query gets no automatic fetch when its Zero row returns. */ () => {
    const restored = waitingForZero.current === key && fromZero;
    waitingForZero.current = enabled && !fromZero ? key : undefined;
    if (restored && refused && !resetting) void refetch({ cancelRefetch: false });
  }, [key, fromZero, enabled, refused, resetting, refetch]);
  return { rest, gate, viaRest, resetting };
}

/** Return a reset timestamp when a feed previously answered by Zero falls back offline with older cached REST data. */
export function useZeroFallbackBoundary(queryKey: QueryKey, fromZero: boolean, fallbackActive: boolean): number | undefined {
  const queryClient = useQueryClient();
  const keyHash = hashKey(queryKey);
  useEffect(/** Track active Zero readers and record the fallback marker so later offline mounts discard pre-Zero cache. */ () => {
    if (!fromZero) return undefined;
    markZeroFeedAnswered(queryClient, keyHash);
    return retainActiveZeroReader(queryClient, keyHash);
  }, [queryClient, keyHash, fromZero]);
  if (fromZero || !fallbackActive) return undefined;
  const answeredAt = zeroFeedAnsweredAt(queryClient, keyHash);
  if (answeredAt === undefined) return undefined;
  const cached = queryClient.getQueryCache().get(keyHash);
  return cached?.state.data !== undefined ? answeredAt : undefined;
}
