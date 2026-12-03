"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import type { ModelEndpoint } from "@/contracts";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";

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
  const endpointRevokedAt = replica && typeof replica === "object" && "zeroReadRevokedAt" in replica
    ? replica.zeroReadRevokedAt : undefined;
  const restEndpoints = replica === undefined || endpointRevokedAt !== undefined;

  const [endpointAnswer, setEndpointAnswer] = useState<EndpointAnswer>();
  const sameOwnerAnswer = endpointAnswer?.key === endpointKey ? endpointAnswer : undefined;
  const endpointBoundary = endpointRevokedAt
    ?? (replica === undefined && sameOwnerAnswer?.source === "zero" ? sameOwnerAnswer : undefined);
  const [clearedEndpointCache, setClearedEndpointCache] = useState<{ key: typeof endpointKey; boundary: typeof endpointBoundary }>();
  const endpointResetting = endpointBoundary !== undefined
    && (clearedEndpointCache?.key !== endpointKey || clearedEndpointCache.boundary !== endpointBoundary);
  // REST listens to endpoint changes only while Zero cannot answer this owner.
  useLiveSubjects([restEndpoints && liveSubject.endpoints(userId)], endpointKey);
  const endpoints = useQuery({
    queryKey: endpointKey,
    queryFn: /** Read the owner's live list; history is its own click-only read. */ ({ signal }) => api.fetchEndpoints(signal),
    enabled: restEndpoints && !endpointResetting,
  });
  if (endpointAnswer && (!sameOwnerAnswer || (endpointRevokedAt !== undefined && endpointResetting))) {
    setEndpointAnswer(undefined);
  } else if (Array.isArray(replica) && (sameOwnerAnswer?.rows !== replica || sameOwnerAnswer.source !== "zero")) {
    setEndpointAnswer({ key: endpointKey, rows: replica, source: "zero" });
  // A held REST list keeps following the REST cache while Zero is pending; a held Zero list does not.
  } else if ((restEndpoints || sameOwnerAnswer?.source === "rest") && !endpointResetting && endpoints.isSuccess && endpoints.data
    && (sameOwnerAnswer?.rows !== endpoints.data || sameOwnerAnswer.source !== "rest")) {
    setEndpointAnswer({ key: endpointKey, rows: endpoints.data, source: "rest" });
  }
  const visibleEndpoints = endpointResetting ? undefined : endpoints.data;
  useEffect(/** Discard pre-Zero REST data and requests before fallback or explicit reauthorization. */ () => {
    if (endpointBoundary === undefined || !endpointResetting) return;
    let active = true;
    void queryClient.resetQueries({ queryKey: endpointKey, exact: true }).then(/** Open a fresh read after cancelling the older request. */ () => {
      if (active) setClearedEndpointCache({ key: endpointKey, boundary: endpointBoundary });
    });
    return () => { active = false; };
  }, [endpointKey, endpointResetting, endpointBoundary, queryClient]);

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

  const heldEndpointData = endpointRevokedAt === undefined || !endpointResetting ? sameOwnerAnswer?.rows : undefined;
  const restEndpointData = restEndpoints ? visibleEndpoints ?? heldEndpointData : heldEndpointData;
  const data = Array.isArray(replica) ? replica : restEndpointData;
  return {
    queryKey: endpointKey,
    data,
    isLoading: data === undefined && (replica === ZERO_PENDING || endpointResetting
      || (restEndpoints && endpoints.isPending && endpoints.fetchStatus !== "idle")),
    error: restEndpoints && !endpointResetting ? endpoints.error : null,
    listRevoked,
  };
}
