"use client";

import { hashKey, type QueryKey, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { accessFailure } from "./benchmark-query";

/** Output of `useZeroRevocationGate` controlling cached-REST visibility after Zero revocation. */
export interface ZeroRevocationGate {
  /** True while Zero is revoked and no fresh post-revocation REST success has settled yet. */
  readonly maskCachedData: boolean;
  /** True while Zero is revoked and the fresh post-revocation REST check is still in flight. */
  readonly awaitingFreshRest: boolean;
  /** True when the post-revocation REST check failed with a 401/403/404 access refusal. */
  readonly accessRefused: boolean;
}

/** Shared revocation gate for Zero-with-REST-fallback hooks: hides pre-revocation cached REST
 *  rows until a fresh post-revocation REST read succeeds, and keeps them hidden on failure. */
export function useZeroRevocationGate({
  queryKey,
  revokedAt,
  enabled,
  rest,
}: {
  queryKey: QueryKey;
  revokedAt: number | undefined;
  enabled: boolean;
  rest: {
    readonly data: unknown;
    readonly error: Error | null;
    readonly fetchStatus: "fetching" | "paused" | "idle";
    readonly errorUpdateCount: number;
  };
}): ZeroRevocationGate {
  const queryClient = useQueryClient();
  const keyHash = hashKey(queryKey);
  const currentDataUpdateCount = queryClient.getQueryState(queryKey)?.dataUpdateCount ?? 0;
  const currentErrorUpdateCount = rest.errorUpdateCount;
  const [gate, setGate] = useState<{
    readonly keyHash: string;
    readonly revokedAt: number;
    readonly dataUpdateCount: number;
    readonly errorUpdateCount: number;
  } | null>(null);

  let activeGate = gate;
  if (revokedAt === undefined) {
    if (gate !== null) {
      activeGate = null;
      setGate(null);
    }
  } else if (gate === null || gate.keyHash !== keyHash || gate.revokedAt !== revokedAt) {
    activeGate = {
      keyHash,
      revokedAt,
      dataUpdateCount: currentDataUpdateCount,
      errorUpdateCount: currentErrorUpdateCount,
    };
    setGate(activeGate);
  }

  const freshSinceRevoke =
    activeGate !== null &&
    rest.data !== undefined &&
    currentDataUpdateCount > activeGate.dataUpdateCount;
  const erroredSinceRevoke =
    activeGate !== null &&
    rest.error !== null &&
    currentErrorUpdateCount > activeGate.errorUpdateCount;
  const awaitingFreshRest = activeGate !== null && !freshSinceRevoke && !erroredSinceRevoke;

  // Changing staleTime on an already-enabled query observer does not auto-refetch, so kick off
  // one active refetch when revocation hits an idle REST observer.
  useEffect(/** Trigger a fresh post-revocation REST read if the active observer is idle. */ () => {
    if (!enabled || !awaitingFreshRest || rest.fetchStatus !== "idle") return;
    void queryClient.refetchQueries(
      {
        type: "active",
        predicate: /** Match this exact REST query key. */ (item) => item.queryHash === keyHash,
      },
      { cancelRefetch: false },
    );
  }, [enabled, awaitingFreshRest, rest.fetchStatus, queryClient, keyHash]);

  if (activeGate === null) {
    return { maskCachedData: false, awaitingFreshRest: false, accessRefused: false };
  }
  return {
    maskCachedData: !freshSinceRevoke,
    awaitingFreshRest,
    accessRefused: erroredSinceRevoke && accessFailure(rest.error),
  };
}
