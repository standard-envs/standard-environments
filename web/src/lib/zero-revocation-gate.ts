"use client";

import { hashKey, partialMatchKey, type QueryClient, type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { accessFailure } from "./benchmark-query";
import { useZeroReadRevokedAt } from "./zero-reads";

/** Output of `useZeroRevocationGate` controlling cached-REST visibility after Zero revocation. */
export interface ZeroRevocationGate {
  /** True while pre-revocation REST cache is resetting or after a 401/403/404 access refusal. */
  readonly maskCachedData: boolean;
  /** True while Zero is revoked and the fresh post-revocation REST check has not settled yet. */
  readonly awaitingFreshRest: boolean;
}

interface PendingReset {
  readonly revokedAt: number;
  readonly settled: Promise<void>;
  readonly done: Promise<void>;
}

interface RefusedRecord {
  readonly updateCount: number;
  readonly rawErrorUpdatedAt: number;
  readonly errorUpdatedAt: number;
  readonly error: unknown;
  readonly seq: number;
}

interface SuccessRecord {
  readonly updateCount: number;
  readonly dataUpdatedAt: number;
  readonly seq: number;
}

interface RetainedRefusal {
  readonly queryKey: QueryKey;
  readonly refusedAt: number;
  readonly seq: number;
}

let cacheEventSequence = 0;

/** Advance and return the shared monotonic event sequence for ordering same-millisecond refusals and recoveries. */
export function nextRefusalEventSeq(): number {
  return ++cacheEventSequence;
}
const clearedRevocationByClient = new WeakMap<QueryClient, Map<string, number>>();
const pendingResetByClient = new WeakMap<QueryClient, Map<string, PendingReset>>();
const refusedByQuery = new WeakMap<object, RefusedRecord>();
const successByQuery = new WeakMap<object, SuccessRecord>();
const manualWriteByQuery = new WeakMap<object, { readonly updateCount: number; readonly dataUpdatedAt: number }>();
const retainedRefusalsByClient = new WeakMap<QueryClient, Map<string, RetainedRefusal>>();
const refusalObserverByClient = new WeakMap<QueryClient, { count: number; unsubscribe: () => void }>();
const persistentClientObserver = new WeakMap<QueryClient, boolean>();

/** Return the newest revocation timestamp already cleared for `(client, keyHash)`. */
function getClearedRevocation(client: QueryClient, keyHash: string): number | undefined {
  return clearedRevocationByClient.get(client)?.get(keyHash);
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

/** Return the `dataUpdateCount` refused by a 401/403/404 on *cachedQuery*, if any. */
function getRefusedUpdateCount(cachedQuery: object | undefined): number | undefined {
  return cachedQuery ? refusedByQuery.get(cachedQuery)?.updateCount : undefined;
}

/** Compute a bounded authorization bucket for custom-benchmark and dataset leaderboard query keys. */
function leaderboardAuthorizationBucket(
  ownerPrefix: readonly unknown[],
  rest: readonly unknown[],
): string {
  const sub = rest[0];
  if (sub === "model-groups") {
    // Keep audience summary, settings, and paginated pages in separate authorization buckets.
    return hashKey([...ownerPrefix, "model-groups", rest[1] ?? "", rest[2] ?? ""]);
  }
  if (typeof sub === "string") {
    return hashKey([...ownerPrefix, sub]);
  }
  if (typeof sub === "object" && sub !== null && !Array.isArray(sub)) {
    const dims = sub as {
      readonly groupId?: unknown;
      readonly partitionId?: unknown;
      readonly revision?: unknown;
    };
    // Standard leaderboard pages share authorization per (owner, group, partition, revision); offset/sort/freshAfter coalesce.
    return hashKey([
      ...ownerPrefix,
      "page",
      dims.groupId ?? null,
      dims.partitionId ?? null,
      dims.revision ?? null,
    ]);
  }
  return hashKey(ownerPrefix);
}

/** Compute a bounded per-authorization-boundary key so pagination/sort/freshAfter coalesce without crossing scopes. */
function retainedAuthorizationBucket(queryKey: QueryKey): string {
  const head = queryKey[0];
  if (head === "corpus-tasks") {
    return hashKey([head, queryKey[1] ?? "", queryKey[5] ?? ""]);
  }
  if (head === "tasks" || head === "improvement-issues") {
    return hashKey(queryKey.slice(0, 3));
  }
  if (head === "dataset-groups") {
    return leaderboardAuthorizationBucket(queryKey.slice(0, 3), queryKey.slice(3));
  }
  if (head === "custom-benchmarks" || head === "datasets") {
    if (queryKey[2] === "community") {
      return hashKey(queryKey.slice(0, 3));
    }
    if (queryKey[3] === "leaderboard") {
      return leaderboardAuthorizationBucket(queryKey.slice(0, 4), queryKey.slice(4));
    }
    return hashKey(queryKey.slice(0, 4));
  }
  if (head === "analyze-metrics") {
    const dims = queryKey[4];
    const scope =
      typeof dims === "object" && dims !== null && !Array.isArray(dims)
        ? (dims as { readonly comparisonScope?: unknown }).comparisonScope ?? null
        : null;
    return hashKey([head, queryKey[1] ?? "", queryKey[2] ?? "", queryKey[3] ?? "", scope]);
  }
  if (head === "analyze-board") {
    let kind = "board";
    if (queryKey[5] === "new-trials") {
      kind = "new-trials";
    } else if (queryKey.includes("status")) {
      kind = "status";
    }
    return hashKey([...queryKey.slice(0, 5), kind]);
  }
  return hashKey(queryKey);
}

/** Record one retained refusal per authorization bucket when a refused query is removed/GC'd from QueryCache. */
function recordRetainedRefusal(
  client: QueryClient,
  queryKey: QueryKey,
  record: RefusedRecord,
): void {
  let byBucket = retainedRefusalsByClient.get(client);
  if (!byBucket) {
    byBucket = new Map();
    retainedRefusalsByClient.set(client, byBucket);
  }
  const bucket = retainedAuthorizationBucket(queryKey);
  const previous = byBucket.get(bucket);
  if (previous && previous.seq > record.seq) {
    return;
  }
  byBucket.set(bucket, {
    queryKey,
    refusedAt: record.errorUpdatedAt,
    seq: record.seq,
  });
}

/** Delete any retained refusal in *queryKey*'s authorization bucket once an authorized fetch succeeds. */
function clearRetainedRefusal(client: QueryClient, queryKey: QueryKey): void {
  const byBucket = retainedRefusalsByClient.get(client);
  if (!byBucket) return;
  byBucket.delete(retainedAuthorizationBucket(queryKey));
}

/** Delete every retained scope refusal matching *matches* (e.g. after a revocation sweep or when a scope empties). */
function pruneRetainedRefusals(
  client: QueryClient,
  matches: (queryKey: readonly unknown[]) => boolean,
): void {
  const byBucket = retainedRefusalsByClient.get(client);
  if (!byBucket) return;
  for (const [bucket, entry] of byBucket) {
    if (matches(entry.queryKey)) {
      byBucket.delete(bucket);
    }
  }
}

/** Persist a refused `dataUpdateCount` on *cachedQuery* with a monotonic sequence for scope checks. */
function recordRefusedUpdateCount(
  cachedQuery: object,
  updateCount: number,
  errorUpdatedAt = 0,
  error: unknown = undefined,
  forceObservedTime = false,
  isExplicitPurge = false,
): RefusedRecord {
  const previous = refusedByQuery.get(cachedQuery);
  if (
    !isExplicitPurge &&
    previous &&
    previous.updateCount === updateCount &&
    previous.error === error &&
    previous.rawErrorUpdatedAt === errorUpdatedAt
  ) {
    return previous;
  }
  const now = Date.now();
  let resolvedErrorAt = errorUpdatedAt > 0 ? errorUpdatedAt : now;
  if (forceObservedTime) {
    resolvedErrorAt = Math.max(errorUpdatedAt, now);
  }
  const next: RefusedRecord = {
    updateCount,
    rawErrorUpdatedAt: errorUpdatedAt,
    errorUpdatedAt: resolvedErrorAt,
    error,
    seq: ++cacheEventSequence,
  };
  refusedByQuery.set(cachedQuery, next);
  return next;
}

/** Record an authorized success on *cachedQuery* so later scope checks know access recovered. */
function recordSuccessUpdate(
  cachedQuery: object,
  updateCount: number,
  dataUpdatedAt: number,
): void {
  if (updateCount <= 0) return;
  const previous = successByQuery.get(cachedQuery);
  if (
    previous &&
    previous.updateCount === updateCount &&
    previous.dataUpdatedAt === dataUpdatedAt
  ) {
    return;
  }
  successByQuery.set(cachedQuery, {
    updateCount,
    dataUpdatedAt,
    seq: ++cacheEventSequence,
  });
}

/** Clear any persisted refusal on *cachedQuery* once newer authorized data succeeds. */
function clearRefusedUpdateCount(cachedQuery: object): void {
  refusedByQuery.delete(cachedQuery);
}

/** Subscribe *client*'s QueryCache so any query's 401/403/404 refusal persists across later 503 retries. */
export function observeQueryCacheRefusals(client: QueryClient): () => void {
  let entry = refusalObserverByClient.get(client);
  if (!entry) {
    // Seed any 401/403/404 refusals already in the cache before this observer attached.
    for (const query of client.getQueryCache().getAll()) {
      if (accessFailure(query.state.error)) {
        const staleErrorStamp = query.state.errorUpdatedAt < query.state.dataUpdatedAt;
        recordRefusedUpdateCount(
          query,
          query.state.dataUpdateCount,
          query.state.errorUpdatedAt,
          query.state.error,
          staleErrorStamp,
        );
      }
    }
    const unsubscribe = client.getQueryCache().subscribe(/** Track per-Query access refusals and GC removals on cache events. */ (event) => {
      if (event.type === "removed") {
        // Retain at most one refusal per scope bucket when a refused query is GC'd/removed.
        if (isQueryAccessRefused(event.query)) {
          const record =
            refusedByQuery.get(event.query) ??
            recordRefusedUpdateCount(
              event.query,
              event.query.state.dataUpdateCount,
              event.query.state.errorUpdatedAt,
              event.query.state.error,
              event.query.state.errorUpdatedAt <= 0,
            );
          recordRetainedRefusal(client, event.query.queryKey, record);
        }
        return;
      }
      if (event.type !== "updated") return;
      const { error, status, dataUpdateCount, errorUpdatedAt, dataUpdatedAt } = event.query.state;
      if (accessFailure(error)) {
        // Ignore invalidate/fetch-start events for an already-recorded refusal so they never bump its sequence.
        const isErrorTransition = event.action.type === "error" || event.action.type === "setState";
        if (!isErrorTransition && refusedByQuery.has(event.query)) {
          return;
        }
        // Session purges write refusals via setState without advancing errorUpdatedAt; stamp observation time then.
        const isExplicitPurge = event.action.type === "setState";
        const forceObservedTime =
          isExplicitPurge || errorUpdatedAt <= 0 || errorUpdatedAt < dataUpdatedAt;
        recordRefusedUpdateCount(
          event.query,
          dataUpdateCount,
          errorUpdatedAt,
          error,
          forceObservedTime,
          isExplicitPurge,
        );
        return;
      }
      if (status === "success" && event.action.type === "success") {
        if (event.action.manual) {
          // Local setQueryData writes never confirm server authorization or clear a refusal marker.
          manualWriteByQuery.set(event.query, { updateCount: dataUpdateCount, dataUpdatedAt });
          const existing = refusedByQuery.get(event.query);
          if (existing && dataUpdateCount > existing.updateCount) {
            refusedByQuery.set(event.query, { ...existing, updateCount: dataUpdateCount });
          }
          return;
        }
        manualWriteByQuery.delete(event.query);
        recordSuccessUpdate(event.query, dataUpdateCount, dataUpdatedAt);
        // Clear any retained refusal for this authorization bucket, even if the Query object was recreated after GC.
        clearRetainedRefusal(client, event.query.queryKey);
        const recorded = getRefusedUpdateCount(event.query);
        if (recorded !== undefined && dataUpdateCount > recorded) {
          clearRefusedUpdateCount(event.query);
        }
      }
    });
    entry = { count: 0, unsubscribe };
    refusalObserverByClient.set(client, entry);
  }
  entry.count += 1;
  let active = true;
  return /** Release one refusal-observer reference on *client*. */ () => {
    if (!active) return;
    active = false;
    const current = refusalObserverByClient.get(client);
    if (!current) return;
    current.count -= 1;
    if (current.count <= 0) {
      current.unsubscribe();
      refusalObserverByClient.delete(client);
    }
  };
}

/** Attach a QueryCache refusal observer for the lifetime of the active QueryClient (GC'd with the client). */
export function useObserveQueryRefusals(): void {
  const queryClient = useQueryClient();
  useEffect(/** Ensure QueryCache refusal tracking stays attached across unmount/remount gaps on this QueryClient. */ () => {
    if (persistentClientObserver.get(queryClient)) return;
    persistentClientObserver.set(queryClient, true);
    observeQueryCacheRefusals(queryClient);
  }, [queryClient]);
}

/** Return true when *cachedQuery* holds an active 401/403/404 refusal or a recorded refusal for its latest data. */
export function isQueryAccessRefused(
  cachedQuery:
    | {
        readonly state: {
          readonly status: string;
          readonly error: unknown;
          readonly dataUpdateCount: number;
        };
      }
    | undefined,
): boolean {
  if (!cachedQuery) return false;
  if (cachedQuery.state.status === "error" && accessFailure(cachedQuery.state.error)) {
    return true;
  }
  const recorded = getRefusedUpdateCount(cachedQuery);
  return recorded !== undefined && cachedQuery.state.dataUpdateCount <= recorded;
}

/** Return the client-clock refusal timestamp and monotonic event sequence for *queryKey* when access-refused, else undefined. */
export function getQueryRefusalBoundary(
  client: QueryClient,
  queryKey: QueryKey,
): { readonly refusedAt: number; readonly seq: number } | undefined {
  const cached = client.getQueryCache().find({ queryKey, exact: true });
  let cachedBoundary: { readonly refusedAt: number; readonly seq: number } | undefined;
  if (cached && isQueryAccessRefused(cached)) {
    const recorded = refusedByQuery.get(cached);
    if (recorded) {
      cachedBoundary = { refusedAt: recorded.errorUpdatedAt, seq: recorded.seq };
    } else {
      cachedBoundary = {
        refusedAt: cached.state.errorUpdatedAt > 0 ? cached.state.errorUpdatedAt : Date.now(),
        seq: 0,
      };
    }
  }
  const bucket = retainedAuthorizationBucket(queryKey);
  const byBucket = retainedRefusalsByClient.get(client);
  const retained = byBucket?.get(bucket);
  let retainedBoundary: { readonly refusedAt: number; readonly seq: number } | undefined;
  if (retained) {
    if (
      cachedBoundary === undefined &&
      cached &&
      cached.state.status === "success" &&
      cached.state.dataUpdateCount > 0
    ) {
      const manualWrite = manualWriteByQuery.get(cached);
      const isObservedManualWrite =
        manualWrite !== undefined &&
        manualWrite.updateCount === cached.state.dataUpdateCount &&
        manualWrite.dataUpdatedAt === cached.state.dataUpdatedAt;
      if (!isObservedManualWrite && cached.state.dataUpdatedAt > retained.refusedAt) {
        byBucket?.delete(bucket);
      } else {
        retainedBoundary = { refusedAt: retained.refusedAt, seq: retained.seq };
      }
    } else {
      retainedBoundary = { refusedAt: retained.refusedAt, seq: retained.seq };
    }
  }
  if (cachedBoundary && retainedBoundary) {
    if (
      retainedBoundary.refusedAt > cachedBoundary.refusedAt ||
      (retainedBoundary.refusedAt === cachedBoundary.refusedAt &&
        retainedBoundary.seq > cachedBoundary.seq)
    ) {
      return retainedBoundary;
    }
    return cachedBoundary;
  }
  return cachedBoundary ?? retainedBoundary;
}

/** Return the client-clock refusal timestamp for *queryKey* when access-refused (including retained GC'd refusals), else undefined. */
export function getQueryRefusalTimestamp(
  client: QueryClient,
  queryKey: QueryKey,
): number | undefined {
  return getQueryRefusalBoundary(client, queryKey)?.refusedAt;
}

/** Return true when any query in *scope* was access-refused more recently than the scope's latest authorized fetch. */
export function isQueryScopeAccessRefused(
  client: QueryClient,
  scope:
    | { readonly queryKey: QueryKey; readonly predicate?: undefined }
    | { readonly queryKey?: undefined; readonly predicate: (queryKey: readonly unknown[]) => boolean },
): boolean {
  const matchesKey = scope.queryKey
    ? /** Match query keys under the scope prefix. */ (candidate: readonly unknown[]) =>
        partialMatchKey(candidate, scope.queryKey)
    : scope.predicate;
  const queries = scope.queryKey
    ? client.getQueryCache().findAll({ queryKey: scope.queryKey })
    : client.getQueryCache().findAll({
        predicate: /** Match queries belonging to the refusal scope. */ (query) =>
          scope.predicate(query.queryKey),
      });
  if (queries.length === 0) {
    // Nothing remains cached in this scope to leak as placeholderData; keep retained refusals for Zero fallback.
    return false;
  }
  let latestRefusalSeq = 0;
  let latestSuccessSeq = 0;
  let latestObservedRefusalAt = 0;
  let latestObservedSuccessAt = 0;
  let latestUnobservedRefusalAt = 0;
  let latestUnobservedSuccessAt = 0;
  let hasObservedRefusal = false;
  let hasUnobservedRefusal = false;
  for (const query of queries) {
    const recSuccess = successByQuery.get(query);
    const manualWrite = manualWriteByQuery.get(query);
    const isObservedManualWrite =
      manualWrite !== undefined &&
      manualWrite.updateCount === query.state.dataUpdateCount &&
      manualWrite.dataUpdatedAt === query.state.dataUpdatedAt;
    if (recSuccess) {
      if (recSuccess.seq > latestSuccessSeq) {
        latestSuccessSeq = recSuccess.seq;
      }
      if (recSuccess.dataUpdatedAt > latestObservedSuccessAt) {
        latestObservedSuccessAt = recSuccess.dataUpdatedAt;
      }
      // If this query succeeded again while the observer was detached, treat its newer timestamp as unobserved recovery.
      if (
        !isObservedManualWrite &&
        query.state.status === "success" &&
        (query.state.dataUpdateCount > recSuccess.updateCount ||
          query.state.dataUpdatedAt > recSuccess.dataUpdatedAt) &&
        query.state.dataUpdatedAt > latestUnobservedSuccessAt
      ) {
        latestUnobservedSuccessAt = query.state.dataUpdatedAt;
      }
    } else if (
      !isObservedManualWrite &&
      query.state.status === "success" &&
      query.state.dataUpdateCount > 0 &&
      query.state.dataUpdatedAt > latestUnobservedSuccessAt
    ) {
      latestUnobservedSuccessAt = query.state.dataUpdatedAt;
    }
    if (!isQueryAccessRefused(query)) continue;
    const recRefusal = refusedByQuery.get(query);
    if (recRefusal) {
      hasObservedRefusal = true;
      if (recRefusal.seq > latestRefusalSeq) {
        latestRefusalSeq = recRefusal.seq;
      }
      if (recRefusal.errorUpdatedAt > latestObservedRefusalAt) {
        latestObservedRefusalAt = recRefusal.errorUpdatedAt;
      }
    } else {
      hasUnobservedRefusal = true;
      if (query.state.errorUpdatedAt > latestUnobservedRefusalAt) {
        latestUnobservedRefusalAt = query.state.errorUpdatedAt;
      }
    }
  }
  // Include retained refusals from GC'd or removed siblings while older sibling entries remain cached.
  const retained = retainedRefusalsByClient.get(client);
  if (retained) {
    for (const entry of retained.values()) {
      if (!matchesKey(entry.queryKey)) continue;
      hasObservedRefusal = true;
      if (entry.seq > latestRefusalSeq) {
        latestRefusalSeq = entry.seq;
      }
      if (entry.refusedAt > latestObservedRefusalAt) {
        latestObservedRefusalAt = entry.refusedAt;
      }
    }
  }
  if (!hasObservedRefusal && !hasUnobservedRefusal) {
    return false;
  }
  const latestRefusalAt = Math.max(latestObservedRefusalAt, latestUnobservedRefusalAt);
  // A strictly newer unobserved authorized success clears the scope; equal timestamps fail closed.
  if (latestUnobservedSuccessAt > latestRefusalAt) {
    return false;
  }
  if (hasObservedRefusal && latestRefusalSeq > latestSuccessSeq) {
    return true;
  }
  if (
    hasUnobservedRefusal &&
    latestUnobservedRefusalAt >= Math.max(latestObservedSuccessAt, latestUnobservedSuccessAt)
  ) {
    return true;
  }
  return false;
}

/** Mask cached query data in place when *queryKey* currently or persistently holds a 401/403/404 refusal. */
export function maskRefusedQueryResult<
  T extends { readonly data: unknown; readonly error: unknown; readonly isPlaceholderData: boolean },
>(client: QueryClient, queryKey: QueryKey, result: T): T {
  if (!accessFailure(result.error) && getQueryRefusalTimestamp(client, queryKey) === undefined) {
    return result;
  }
  return { ...result, data: undefined, isPlaceholderData: false };
}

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
  const matches = predicate
    ? predicate
    : /** Match queries sharing the *scopeKey* prefix. */ (candidate: readonly unknown[]) =>
        scopeKey.every(/** Match prefix segment. */ (part, i) => candidate[i] === part);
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
      const isAuthorizedSuccess =
        event.query.state.status === "success" &&
        event.action.type === "success" &&
        !event.action.manual;
      if (fenceCachedRows && isRefusal && event.action.type === "error") {
        for (const sibling of queryClient.getQueryCache().findAll({
          predicate: /** Fence only sibling queries in this authorization scope. */ (query) =>
            query !== event.query && matches(query.queryKey),
        })) {
          recordRefusedUpdateCount(sibling, sibling.state.dataUpdateCount, event.query.state.errorUpdatedAt);
        }
        // Cancel synchronously before another promise can publish a pre-refusal response as a newer success.
        void queryClient.cancelQueries({
          predicate: /** Cancel only sibling reads already in flight at this refusal. */ (query) =>
            query !== event.query && matches(query.queryKey) && query.state.fetchStatus === "fetching",
        });
      }
      if (isRefusal || isAuthorizedSuccess) {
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
      pruneRetainedRefusals(client, /** Match retained refusals in this cleared revocation scope. */ (queryKey) =>
        matches({ queryKey, queryHash: hashKey(queryKey) }),
      );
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
  const cachedQuery = queryClient.getQueryCache().get(keyHash);
  const dataUpdateCount = cachedQuery?.state.dataUpdateCount ?? 0;
  const activeAccessRefusal = rest.isError && accessFailure(rest.error);
  const recordedRefusal = getRefusedUpdateCount(cachedQuery);

  useEffect(/** Persist access refusals on the Query instance so remounts stay closed while GC drops them. */ () => {
    if (resetting || !cachedQuery) return;
    if (activeAccessRefusal) {
      const staleErrorStamp = cachedQuery.state.errorUpdatedAt < cachedQuery.state.dataUpdatedAt;
      recordRefusedUpdateCount(
        cachedQuery,
        dataUpdateCount,
        cachedQuery.state.errorUpdatedAt,
        cachedQuery.state.error,
        staleErrorStamp,
      );
    } else if (recordedRefusal !== undefined && dataUpdateCount > recordedRefusal) {
      clearRefusedUpdateCount(cachedQuery);
      clearRetainedRefusal(queryClient, cachedQuery.queryKey);
    }
  }, [queryClient, cachedQuery, resetting, activeAccessRefusal, dataUpdateCount, recordedRefusal]);

  const accessRefused =
    activeAccessRefusal ||
    (!resetting && recordedRefusal !== undefined && dataUpdateCount <= recordedRefusal);
  const hasRealData = rest.data !== undefined && !rest.isPlaceholderData;
  const awaitingFreshRest =
    enabled &&
    (resetting || (effectiveRevokedAt !== undefined && !hasRealData && rest.error === null));
  return {
    maskCachedData: resetting || awaitingFreshRest || accessRefused,
    awaitingFreshRest,
  };
}
