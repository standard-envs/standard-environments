"use client";

import { hashKey, type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { accessFailure } from "./benchmark-query";

/** Output of `useZeroRevocationGate` controlling cached-REST visibility after Zero revocation. */
export interface ZeroRevocationGate {
  /** True while pre-revocation REST cache is resetting or after a 401/403/404 access refusal. */
  readonly maskCachedData: boolean;
  /** True while Zero is revoked and the fresh post-revocation REST check has not settled yet. */
  readonly awaitingFreshRest: boolean;
}

/** Cancel any in-flight pre-revocation REST read and remove cached rows when a revocation starts. */
export function useZeroRevocationReset(
  queryKey: QueryKey,
  revokedAt: number | undefined,
): boolean {
  const queryClient = useQueryClient();
  const keyHash = hashKey(queryKey);
  const [cleared, setCleared] = useState<{
    readonly keyHash: string;
    readonly revokedAt: number;
  } | null>(null);

  if (revokedAt === undefined && cleared !== null) {
    setCleared(null);
  }
  const resetting =
    revokedAt !== undefined &&
    (cleared === null || cleared.keyHash !== keyHash || cleared.revokedAt !== revokedAt);

  useEffect(/** Cancel in-flight pre-revocation REST fetches and wipe cached rows before enabling REST. */ () => {
    if (revokedAt === undefined || !resetting) return;
    let active = true;
    const match = {
      predicate: /** Match this exact REST query key. */ (item: { readonly queryHash: string }) =>
        item.queryHash === keyHash,
    };
    void queryClient
      .cancelQueries(match)
      .then(/** Reset matched query state in place so placeholderData drops pre-revocation rows. */ () =>
        queryClient.resetQueries(match),
      )
      .then(/** Remove the old query entry and reopen REST for a fresh post-revocation read. */ () => {
        queryClient.removeQueries(match);
        if (active) setCleared({ keyHash, revokedAt });
      });
    return /** Ignore completion if unmounted or if the revocation boundary moved. */ () => {
      active = false;
    };
  }, [keyHash, revokedAt, resetting, queryClient]);

  return resetting;
}

/** Shared revocation gate for Zero-with-REST-fallback hooks: masks rows during revocation reset
 *  and fails closed whenever REST refuses access with 401, 403, or 404. */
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
  const [refused, setRefused] = useState<{
    readonly keyHash: string;
    readonly dataUpdateCount: number;
  } | null>(null);

  const activeAccessRefusal = rest.isError && accessFailure(rest.error);
  let refusedCache = refused;
  if (activeAccessRefusal) {
    if (refused?.keyHash !== keyHash || refused.dataUpdateCount !== dataUpdateCount) {
      refusedCache = { keyHash, dataUpdateCount };
      setRefused(refusedCache);
    }
  } else if (
    refused !== null &&
    (refused.keyHash !== keyHash || dataUpdateCount > refused.dataUpdateCount || resetting)
  ) {
    refusedCache = null;
    setRefused(null);
  }

  const accessRefused =
    activeAccessRefusal ||
    (refusedCache !== null &&
      refusedCache.keyHash === keyHash &&
      dataUpdateCount <= refusedCache.dataUpdateCount);
  const hasRealData = rest.data !== undefined && !rest.isPlaceholderData;
  const awaitingFreshRest =
    revokedAt !== undefined && enabled && (resetting || (!hasRealData && rest.error === null));
  return {
    maskCachedData: resetting || awaitingFreshRest || accessRefused,
    awaitingFreshRest,
  };
}
