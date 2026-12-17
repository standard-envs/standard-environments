"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import type { ModelEndpoint } from "@/contracts";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked } from "@/lib/zero-reads";
import { clearZeroFeedAnswered, isKeyAccessRefused, useZeroFallbackBoundary, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import * as api from "./client";
import type { useVaultReplica } from "./vault-zero";

/** The endpoint list's existing owner-scoped REST cache key. */
export const endpointQueryKey = (userId: string) => ["endpoints", userId] as const;

type EndpointReplica = ReturnType<typeof useVaultReplica>["endpoints"];

interface EndpointAnswer {
  readonly key: ReturnType<typeof endpointQueryKey>;
  readonly rows: readonly ModelEndpoint[];
  readonly source: "zero" | "rest";
}

/** Keep the owner's latest authorized endpoint answer through transport changes and optional history reads. */
export function useVaultEndpoints(userId: string, replica: EndpointReplica) {
  const queryClient = useQueryClient();
  const endpointKey = useMemo(() => endpointQueryKey(userId), [userId]);
  const endpointRevokedAt = isZeroRevoked(replica) ? replica.zeroReadRevokedAt : undefined;
  const endpointRefused = isKeyAccessRefused(queryClient, endpointKey);
  const restEndpoints = endpointRefused || replica === undefined || endpointRevokedAt !== undefined;

  const [endpointAnswer, setEndpointAnswer] = useState<EndpointAnswer>();
  const sameOwnerAnswer = endpointAnswer?.key === endpointKey ? endpointAnswer : undefined;
  const fallbackBoundary = useZeroFallbackBoundary(endpointKey, !endpointRefused && Array.isArray(replica), replica === undefined && sameOwnerAnswer?.source !== "zero");
  const disconnectBoundary = replica === undefined && sameOwnerAnswer?.source === "zero" ? sameOwnerAnswer : undefined;
  const [clearedDisconnectCache, setClearedDisconnectCache] = useState<{ key: typeof endpointKey; boundary: typeof disconnectBoundary }>();
  const disconnectResetting = disconnectBoundary !== undefined
    && (clearedDisconnectCache?.key !== endpointKey || clearedDisconnectCache.boundary !== disconnectBoundary);
  const effectiveRevokedAt = endpointRevokedAt !== undefined && fallbackBoundary !== undefined
    ? Math.max(endpointRevokedAt, fallbackBoundary)
    : endpointRevokedAt ?? fallbackBoundary;
  const revocationResetting = useZeroRevocationReset(endpointKey, effectiveRevokedAt);
  const endpointResetting = revocationResetting || disconnectResetting;
  // REST listens to endpoint changes only while Zero cannot answer this owner.
  useLiveSubjects([restEndpoints && liveSubject.endpoints(userId)], endpointKey);
  const endpoints = useQuery({
    queryKey: endpointKey,
    queryFn: /** Read the owner's live list; history is its own click-only read. */ ({ signal }) => api.fetchEndpoints(signal),
    enabled: restEndpoints && !endpointResetting,
    ...(endpointRefused || effectiveRevokedAt !== undefined ? { staleTime: 0 } : {}),
  });
  const gate = useZeroRevocationGate({
    queryKey: endpointKey,
    revokedAt: effectiveRevokedAt,
    resetting: revocationResetting,
    enabled: restEndpoints,
    rest: endpoints,
  });
  const accessRefused = gate.refusalError !== undefined;
  const replicaRows = !accessRefused && Array.isArray(replica) ? replica : undefined;
  if (endpointAnswer && (!sameOwnerAnswer || accessRefused || (endpointRevokedAt !== undefined && revocationResetting))) {
    setEndpointAnswer(undefined);
  } else if (replicaRows && (!sameOwnerAnswer || sameOwnerAnswer.rows !== replicaRows || sameOwnerAnswer.source !== "zero")) {
    setEndpointAnswer({ key: endpointKey, rows: replicaRows, source: "zero" });
  // A held REST list keeps following the REST cache while Zero is pending; a held Zero list does not.
  } else if ((restEndpoints || sameOwnerAnswer?.source === "rest") && !endpointResetting && !gate.maskCachedData && endpoints.isSuccess && endpoints.data
    && (sameOwnerAnswer?.rows !== endpoints.data || sameOwnerAnswer.source !== "rest")) {
    setEndpointAnswer({ key: endpointKey, rows: endpoints.data, source: "rest" });
  }
  const visibleEndpoints = endpointResetting || gate.maskCachedData ? undefined : endpoints.data;
  useEffect(/** Discard pre-Zero REST data and requests before disconnect fallback. */ () => {
    if (disconnectBoundary === undefined || !disconnectResetting) return;
    let active = true;
    clearZeroFeedAnswered(queryClient, endpointKey);
    void queryClient.resetQueries({ queryKey: endpointKey, exact: true }).then(/** Open a fresh read after cancelling the older request. */ () => {
      if (active) setClearedDisconnectCache({ key: endpointKey, boundary: disconnectBoundary });
    });
    return () => { active = false; };
  }, [endpointKey, disconnectResetting, disconnectBoundary, queryClient]);

  const historyScope = useMemo(
    /** A new viewer or authority gets an independent group of optional history requests. */ () => ({ requests: new Set<AbortController>() }),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- These authorization boundaries replace the request group.
    [userId, endpointRevokedAt],
  );
  useEffect(/** Cancel only in-flight history requests; StrictMode cleanup leaves later clicks usable. */ () => () => {
    for (const controller of historyScope.requests) controller.abort();
    historyScope.requests.clear();
  }, [historyScope]);

  /** Read revoked history only for the current explicit owner request. */
  const listRevoked = useCallback(async () => {
    const controller = new AbortController();
    historyScope.requests.add(controller);
    // Review, shown invalid: `GET /settings/endpoints` never answers 403 (`get_current_user` gives 401, profile
    // checks refuse writes only), so neither this read nor the list read clears rows on a refusal.
    try {
      const rows = await api.fetchEndpoints(controller.signal, true);
      controller.signal.throwIfAborted();
      return rows.filter(/** REST authenticates the owner; history contains only revoked rows. */ (row) => !!row.revokedAt);
    } finally {
      historyScope.requests.delete(controller);
    }
  }, [historyScope]);

  const heldEndpointData = accessRefused || (endpointRevokedAt !== undefined && gate.maskCachedData) ? undefined : sameOwnerAnswer?.rows;
  const restEndpointData = restEndpoints ? visibleEndpoints ?? heldEndpointData : heldEndpointData;
  const data = replicaRows ?? restEndpointData;
  let error: Error | null = null;
  if (accessRefused) {
    error = endpoints.error ?? (gate.refusalError instanceof Error ? gate.refusalError : null);
  } else if (restEndpoints && !endpointResetting) {
    error = endpoints.error;
  }
  return {
    queryKey: endpointKey,
    data,
    isLoading: data === undefined && (replica === ZERO_PENDING || endpointResetting || gate.awaitingFreshRest
      || (restEndpoints && endpoints.isPending && endpoints.fetchStatus !== "idle")),
    error,
    listRevoked,
  };
}
