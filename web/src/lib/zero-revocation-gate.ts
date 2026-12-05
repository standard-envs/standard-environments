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

const clearedRevocationByClient = new WeakMap<QueryClient, Map<string, number>>();
const pendingResetByClient = new WeakMap<QueryClient, Map<string, { readonly revokedAt: number; readonly promise: Promise<void> }>>();
const refusedUpdateByClient = new WeakMap<QueryClient, Map<string, number>>();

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

/** Return the `dataUpdateCount` refused by a 401/403/404 for `(client, keyHash)`, if any. */
function getRefusedUpdateCount(client: QueryClient, keyHash: string): number | undefined {
  return refusedUpdateByClient.get(client)?.get(keyHash);
}

/** Persist a refused `dataUpdateCount` on *client* so remounts never resurrect refused rows. */
function recordRefusedUpdateCount(client: QueryClient, keyHash: string, updateCount: number): void {
  let byKey = refusedUpdateByClient.get(client);
  if (!byKey) {
    byKey = new Map();
    refusedUpdateByClient.set(client, byKey);
  }
  byKey.set(keyHash, updateCount);
}

/** Clear any persisted refusal for `(client, keyHash)` once newer data succeeds or cache resets. */
function clearRefusedUpdateCount(client: QueryClient, keyHash: string): void {
  refusedUpdateByClient.get(client)?.delete(keyHash);
}

/** Cancel, reset in place, and remove `(client, keyHash)` once per `(keyHash, revokedAt)` boundary. */
function clearRevokedQuery(client: QueryClient, keyHash: string, revokedAt: number): Promise<void> {
  const alreadyCleared = getClearedRevocation(client, keyHash);
  if (alreadyCleared !== undefined && alreadyCleared >= revokedAt) {
    return Promise.resolve();
  }
  let pending = pendingResetByClient.get(client);
  if (!pending) {
    pending = new Map();
    pendingResetByClient.set(client, pending);
  }
  const existing = pending.get(keyHash);
  if (existing && existing.revokedAt >= revokedAt) {
    return existing.promise;
  }
  const match = {
    predicate: /** Match this exact REST query key. */ (item: { readonly queryHash: string }) =>
      item.queryHash === keyHash,
  };
  const promise = client
    .cancelQueries(match)
    .then(/** Reset matched query state in place so placeholderData drops pre-revocation rows. */ () =>
      client.resetQueries(match),
    )
    .then(/** Remove the old query entry and record this revocation boundary as cleared. */ () => {
      client.removeQueries(match);
      recordClearedRevocation(client, keyHash, revokedAt);
      clearRefusedUpdateCount(client, keyHash);
    })
    .finally(/** Drop the in-flight reset entry once this boundary settles. */ () => {
      if (pending?.get(keyHash)?.promise === promise) {
        pending.delete(keyHash);
      }
    });
  pending.set(keyHash, { revokedAt, promise });
  return promise;
}

/** Cancel any in-flight pre-revocation REST read and remove cached rows when a revocation starts. */
export function useZeroRevocationReset(
  queryKey: QueryKey,
  revokedAt: number | undefined,
): boolean {
  const queryClient = useQueryClient();
  const providerRevokedAt = useZeroReadRevokedAt();
  const keyHash = hashKey(queryKey);
  const effectiveRevokedAt =
    revokedAt !== undefined && providerRevokedAt !== undefined
      ? Math.max(revokedAt, providerRevokedAt)
      : (revokedAt ?? providerRevokedAt);
  const [, setResetTick] = useState(0);

  const lastClearedAt = getClearedRevocation(queryClient, keyHash);
  const resetting =
    effectiveRevokedAt !== undefined &&
    (lastClearedAt === undefined || lastClearedAt < effectiveRevokedAt);

  useEffect(/** Cancel in-flight pre-revocation REST fetches and wipe cached rows before enabling REST. */ () => {
    if (effectiveRevokedAt === undefined || !resetting) return;
    let active = true;
    void clearRevokedQuery(queryClient, keyHash, effectiveRevokedAt).then(
      /** Re-render once the revocation cache reset completes. */ () => {
        if (active) setResetTick(/** Advance tick after clearing pre-revocation cache. */ (tick) => tick + 1);
      },
    );
    return /** Ignore completion if unmounted or if the revocation boundary moved. */ () => {
      active = false;
    };
  }, [keyHash, effectiveRevokedAt, resetting, queryClient]);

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
  const keyHash = hashKey(queryKey);
  const dataUpdateCount = queryClient.getQueryState(queryKey)?.dataUpdateCount ?? 0;
  const activeAccessRefusal = rest.isError && accessFailure(rest.error);
  const recordedRefusal = getRefusedUpdateCount(queryClient, keyHash);

  useEffect(/** Persist access refusals on the QueryClient so remounts never reveal refused rows. */ () => {
    if (resetting) return;
    if (activeAccessRefusal) {
      recordRefusedUpdateCount(queryClient, keyHash, dataUpdateCount);
    } else if (recordedRefusal !== undefined && dataUpdateCount > recordedRefusal) {
      clearRefusedUpdateCount(queryClient, keyHash);
    }
  }, [queryClient, keyHash, resetting, activeAccessRefusal, dataUpdateCount, recordedRefusal]);

  const accessRefused =
    activeAccessRefusal ||
    (!resetting && recordedRefusal !== undefined && dataUpdateCount <= recordedRefusal);
  const hasRealData = rest.data !== undefined && !rest.isPlaceholderData;
  const awaitingFreshRest =
    enabled &&
    (resetting || (revokedAt !== undefined && !hasRealData && rest.error === null));
  return {
    maskCachedData: resetting || awaitingFreshRest || accessRefused,
    awaitingFreshRest,
  };
}
