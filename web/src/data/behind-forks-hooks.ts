import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroCustomBenchmark } from "@/lib/zero-reads";

import { fetchBehindForksSummary } from "./custom-benchmarks-client";

/** Query keys for a custom benchmark's behind-forks list and owner summary. */
export const behindForksKeys = {
  list: /** Key prefix covering both the behind-forks list and summary queries. */ (
    devUserId: string,
    benchmarkId: string,
  ) => ["custom-benchmarks", devUserId, benchmarkId, "behind-forks"] as const,
  summary: /** Exact key for the owner's behind-forks summary query. */ (
    devUserId: string,
    benchmarkId: string,
  ) => ["custom-benchmarks", devUserId, benchmarkId, "behind-forks", "summary"] as const,
};

let nextSummaryFallbackOrder = 0;

/** Checks only whether the owner's header should offer Update all, reading Zero when available. */
export function useBehindForksSummary(devUserId: string, benchmarkId: string, enabled: boolean) {
  const queryClient = useQueryClient();
  const zeroRaw = useZeroCustomBenchmark(benchmarkId, enabled);
  const zeroPending = enabled && zeroRaw === ZERO_PENDING;
  const zeroRevokedAt = enabled && isZeroRevoked(zeroRaw) ? zeroRaw.zeroReadRevokedAt : 0;
  const zeroRow = enabled && zeroRaw && zeroRaw !== ZERO_PENDING && !isZeroRevoked(zeroRaw) ? zeroRaw : undefined;
  const zeroBehind = zeroRow?.behindForks != null && zeroRow.behindForks.ownerId === devUserId
    ? zeroRow.behindForks.hasUpdates
    : undefined;
  const scopeKey = `${devUserId}:${benchmarkId}`;
  const inZero = enabled && (zeroPending || zeroBehind !== undefined);
  const restEnabled = enabled && !zeroPending && zeroBehind === undefined;
  const [fallbackState, setFallbackState] = useState<{
    readonly key: string;
    readonly hadZero: boolean;
    readonly revokedAt: number;
    readonly boundaryOrder: number;
  }>(/** Initialize fallback boundary from initial Zero and revocation state. */ () => ({
    key: scopeKey,
    hadZero: inZero,
    revokedAt: zeroRevokedAt,
    boundaryOrder: zeroRevokedAt > 0 ? ++nextSummaryFallbackOrder : 0,
  }));
  const [settled, setSettled] = useState<{
    readonly key: string;
    readonly order: number;
    readonly kind: "data" | "error";
  } | null>(null);
  let activeFallback = fallbackState;
  if (fallbackState.key !== scopeKey) {
    activeFallback = {
      key: scopeKey,
      hadZero: inZero,
      revokedAt: zeroRevokedAt,
      boundaryOrder: zeroRevokedAt > 0 ? ++nextSummaryFallbackOrder : 0,
    };
    setFallbackState(activeFallback);
  } else if (inZero && !fallbackState.hadZero) {
    activeFallback = { ...fallbackState, hadZero: true, revokedAt: 0 };
    setFallbackState(activeFallback);
  } else if (
    restEnabled &&
    (fallbackState.hadZero || (zeroRevokedAt > 0 && zeroRevokedAt !== fallbackState.revokedAt))
  ) {
    activeFallback = {
      key: scopeKey,
      hadZero: false,
      revokedAt: zeroRevokedAt,
      boundaryOrder: ++nextSummaryFallbackOrder,
    };
    setFallbackState(activeFallback);
  }
  const inFlightOrderRef = useRef(0);
  const query = useQuery({
    queryKey: behindForksKeys.summary(devUserId, benchmarkId),
    enabled: restEnabled,
    retry: false,
    /** Fetch behind-forks summary over REST and record monotonic settlement order. */
    queryFn: async ({ signal }) => {
      const order = ++nextSummaryFallbackOrder;
      inFlightOrderRef.current = order;
      try {
        const result = await fetchBehindForksSummary(benchmarkId, signal);
        setSettled({ key: scopeKey, order, kind: "data" });
        return result;
      } catch (err) {
        if (!signal.aborted) setSettled({ key: scopeKey, order, kind: "error" });
        throw err;
      } finally {
        if (inFlightOrderRef.current === order) inFlightOrderRef.current = 0;
      }
    },
  });
  const boundaryOrder = activeFallback.boundaryOrder;
  const settledOrder = settled?.key === scopeKey ? settled.order : 0;
  const refetchedBoundaryRef = useRef(0);
  const { refetch } = query;
  useEffect(
    /** Force a fresh REST read past staleTime whenever Zero exits or revokes. */
    () => {
      if (!restEnabled || boundaryOrder === 0 || boundaryOrder <= refetchedBoundaryRef.current) return;
      if (inFlightOrderRef.current > boundaryOrder || settledOrder > boundaryOrder) {
        refetchedBoundaryRef.current = boundaryOrder;
        return;
      }
      let active = true;
      let triggered = false;
      const previousRefetched = refetchedBoundaryRef.current;
      refetchedBoundaryRef.current = boundaryOrder;
      void queryClient
        .cancelQueries({ queryKey: behindForksKeys.summary(devUserId, benchmarkId), exact: true })
        .then(
          /** Trigger fresh REST summary fetch if the effect is still active. */
          () => {
            if (!active) return;
            triggered = true;
            if (inFlightOrderRef.current > boundaryOrder) return;
            void refetch();
          },
        );
      return (
        /** Prevent post-unmount refetch and allow re-entry if interrupted before firing. */ () => {
          active = false;
          if (!triggered && refetchedBoundaryRef.current === boundaryOrder) {
            refetchedBoundaryRef.current = previousRefetched;
          }
        }
      );
    },
    [benchmarkId, boundaryOrder, devUserId, queryClient, refetch, restEnabled, settledOrder],
  );
  if (zeroBehind !== undefined) {
    return {
      ...query,
      data: zeroBehind,
      isPending: false as const,
      isLoading: false as const,
      isError: false as const,
      error: null,
      status: "success" as const,
    };
  }
  const freshData = settled?.key === scopeKey && settled.kind === "data" && settledOrder > boundaryOrder;
  const freshError = query.isError && settled?.key === scopeKey && settled.kind === "error" && settledOrder > boundaryOrder;
  const staleAfterZero = boundaryOrder > 0 && !freshData;
  if (zeroPending || (staleAfterZero && !freshError)) {
    return {
      ...query,
      data: undefined,
      isPending: true as const,
      isLoading: true as const,
    };
  }
  return staleAfterZero ? { ...query, data: undefined } : query;
}
