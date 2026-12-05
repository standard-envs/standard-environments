"use client";

import { hashKey, type QueryClient, type QueryKey, useQueryClient } from "@tanstack/react-query";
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

const clearedRevocationByClient = new WeakMap<QueryClient, Map<string, number>>();
const pendingResetByClient = new WeakMap<QueryClient, Map<string, PendingReset>>();
const refusedUpdateByQuery = new WeakMap<object, number>();
const refusalObserverByClient = new WeakMap<QueryClient, { count: number; unsubscribe: () => void }>();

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
  return cachedQuery ? refusedUpdateByQuery.get(cachedQuery) : undefined;
}

/** Persist a refused `dataUpdateCount` on *cachedQuery* so remounts stay closed while GC clears it. */
function recordRefusedUpdateCount(cachedQuery: object, updateCount: number): void {
  refusedUpdateByQuery.set(cachedQuery, updateCount);
}

/** Clear any persisted refusal on *cachedQuery* once newer authorized data succeeds. */
function clearRefusedUpdateCount(cachedQuery: object): void {
  refusedUpdateByQuery.delete(cachedQuery);
}

/** Subscribe *client*'s QueryCache so any query's 401/403/404 refusal persists across later 503 retries. */
export function observeQueryCacheRefusals(client: QueryClient): () => void {
  let entry = refusalObserverByClient.get(client);
  if (!entry) {
    const unsubscribe = client.getQueryCache().subscribe(/** Track per-Query access refusals on cache updates. */ (event) => {
      if (event.type !== "updated") return;
      if (accessFailure(event.query.state.error)) {
        recordRefusedUpdateCount(event.query, event.query.state.dataUpdateCount);
        return;
      }
      if (event.query.state.status === "success") {
        const recorded = getRefusedUpdateCount(event.query);
        if (recorded !== undefined && event.query.state.dataUpdateCount > recorded) {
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

/** Attach QueryCache refusal tracking for the active QueryClient while mounted. */
export function useObserveQueryRefusals(): void {
  const queryClient = useQueryClient();
  useEffect(/** Keep QueryCache refusal persistence active while this component is mounted. */ () =>
    observeQueryCacheRefusals(queryClient),
  [queryClient]);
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
  const done: Promise<void> = settled.then(/** Follow any superseding sweep so superseded callers also wake up. */ () => {
    const latest = pending?.get(scopeHash);
    if (latest && latest.settled !== settled) {
      return latest.done;
    }
  });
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
    );
    return /** Ignore completion if unmounted or if the revocation boundary moved. */ () => {
      active = false;
    };
    // `scopeMatch` tracks `scopeHash` so callers can pass inline predicates without re-running resets.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keyHash, scopeHash, effectiveRevokedAt, resetting, queryClient]);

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
      recordRefusedUpdateCount(cachedQuery, dataUpdateCount);
    } else if (recordedRefusal !== undefined && dataUpdateCount > recordedRefusal) {
      clearRefusedUpdateCount(cachedQuery);
    }
  }, [cachedQuery, resetting, activeAccessRefusal, dataUpdateCount, recordedRefusal]);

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
