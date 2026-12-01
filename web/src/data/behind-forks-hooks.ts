import { type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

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

type SummarySettlement = {
  readonly order: number;
  readonly kind: "data" | "error";
};

type SummaryScopeState = {
  inFlightOrder: number;
  settled: SummarySettlement | null;
  readonly listeners: Set<() => void>;
};

let nextSummaryFallbackOrder = 0;
const summaryScopeStates = new WeakMap<QueryClient, Map<string, SummaryScopeState>>();

/** Return or create shared fallback settlement state for one QueryClient and summary scope. */
function summaryScopeState(queryClient: QueryClient, scopeKey: string): SummaryScopeState {
  let scopes = summaryScopeStates.get(queryClient);
  if (scopes === undefined) {
    scopes = new Map();
    summaryScopeStates.set(queryClient, scopes);
  }
  let state = scopes.get(scopeKey);
  if (state === undefined) {
    state = { inFlightOrder: 0, settled: null, listeners: new Set() };
    scopes.set(scopeKey, state);
  }
  return state;
}

/** Record a settled summary fetch and notify every observer sharing this QueryClient scope. */
function recordSummarySettlement(
  queryClient: QueryClient,
  scopeKey: string,
  settled: SummarySettlement,
): void {
  const state = summaryScopeState(queryClient, scopeKey);
  state.settled = settled;
  for (const listener of state.listeners) listener();
}

/** Track an active summary REST request across every observer sharing this QueryClient scope. */
function markSummaryInFlight(queryClient: QueryClient, scopeKey: string, order: number): void {
  summaryScopeState(queryClient, scopeKey).inFlightOrder = order;
}

/** Clear an active summary REST request if no newer fetch superseded it. */
function clearSummaryInFlight(queryClient: QueryClient, scopeKey: string, order: number): void {
  const state = summaryScopeState(queryClient, scopeKey);
  if (state.inFlightOrder === order) state.inFlightOrder = 0;
}

/** Return the server-side snapshot for shared summary settlement state. */
function serverSummarySettlement(): SummarySettlement | null {
  return null;
}

/** Checks only whether the owner's header should offer Update all, reading Zero when available. */
export function useBehindForksSummary(devUserId: string, benchmarkId: string, enabled: boolean) {
  const queryClient = useQueryClient();
  const zeroRaw = useZeroCustomBenchmark(benchmarkId, enabled);
  const zeroPending = enabled && zeroRaw === ZERO_PENDING;
  const zeroRevokedAt = enabled && isZeroRevoked(zeroRaw) ? zeroRaw.zeroReadRevokedAt : 0;
  const zeroRow = enabled && zeroRaw && zeroRaw !== ZERO_PENDING && !isZeroRevoked(zeroRaw) ? zeroRaw : undefined;
  const zeroBehind =
    zeroRow?.behindForks !== undefined &&
    zeroRow.behindForks !== null &&
    zeroRow.behindForks.ownerId === devUserId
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
  const subscribeSettled = useCallback(
    /** Subscribe this observer to shared settlement updates for the current scope. */
    (listener: () => void) => {
      const state = summaryScopeState(queryClient, scopeKey);
      state.listeners.add(listener);
      return (
        /** Unsubscribe this observer from shared settlement updates. */ () => {
          state.listeners.delete(listener);
        }
      );
    },
    [queryClient, scopeKey],
  );
  const readSettled = useCallback(
    /** Read the latest shared settlement for the current scope. */
    () => summaryScopeState(queryClient, scopeKey).settled,
    [queryClient, scopeKey],
  );
  const settled = useSyncExternalStore(subscribeSettled, readSettled, serverSummarySettlement);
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
  const query = useQuery({
    queryKey: behindForksKeys.summary(devUserId, benchmarkId),
    enabled: restEnabled,
    retry: false,
    /** Fetch behind-forks summary over REST and record monotonic settlement order. */
    queryFn: async ({ signal }) => {
      const order = ++nextSummaryFallbackOrder;
      markSummaryInFlight(queryClient, scopeKey, order);
      try {
        const result = await fetchBehindForksSummary(benchmarkId, signal);
        recordSummarySettlement(queryClient, scopeKey, { order, kind: "data" });
        return result;
      } catch (err) {
        if (!signal.aborted) recordSummarySettlement(queryClient, scopeKey, { order, kind: "error" });
        throw err;
      } finally {
        clearSummaryInFlight(queryClient, scopeKey, order);
      }
    },
  });
  const boundaryOrder = activeFallback.boundaryOrder;
  const settledOrder = settled?.order ?? 0;
  const refetchedBoundaryRef = useRef(0);
  const { refetch } = query;
  useEffect(
    /** Force a fresh REST read past staleTime whenever Zero exits or revokes. */
    () => {
      if (!restEnabled || boundaryOrder === 0 || boundaryOrder <= refetchedBoundaryRef.current) return;
      const scope = summaryScopeState(queryClient, scopeKey);
      if (scope.inFlightOrder > boundaryOrder || settledOrder > boundaryOrder) {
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
            const current = summaryScopeState(queryClient, scopeKey);
            if (
              current.inFlightOrder > boundaryOrder ||
              (current.settled !== null && current.settled.order > boundaryOrder)
            ) {
              return;
            }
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
    [benchmarkId, boundaryOrder, devUserId, queryClient, refetch, restEnabled, scopeKey, settledOrder],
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
  const freshData = settled !== null && settled.kind === "data" && settledOrder > boundaryOrder;
  const freshError = query.isError && settled !== null && settled.kind === "error" && settledOrder > boundaryOrder;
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
