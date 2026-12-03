"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import type { ModelEndpoint } from "@/contracts";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { refusedAccess } from "@/lib/query-client";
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
  const committedSource = useRef({ key: endpointKey, zeroAnswers: 0 });
  useLayoutEffect(/** Count committed complete Zero answers, which outrank REST reads begun before them. */ () => {
    const zeroAnswers = committedSource.current.zeroAnswers + (Array.isArray(replica) ? 1 : 0);
    committedSource.current = { key: endpointKey, zeroAnswers };
  }, [endpointKey, replica]);
  const [refusals, setRefusals] = useState(0);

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
    queryFn: /** An authorization refusal discards the held answer alongside the shared REST cache. */ async ({ signal }) => {
      const { zeroAnswers } = committedSource.current;
      try {
        return await api.fetchEndpoints(signal);
      } catch (error) {
        if (!signal.aborted && committedSource.current.key === endpointKey && committedSource.current.zeroAnswers === zeroAnswers
          && error instanceof api.ApiRequestError && refusedAccess(error)) {
          setEndpointAnswer(/** A refused owner answer cannot return during a retry. */ (current) => current?.key === endpointKey ? undefined : current);
          setRefusals(/** End this owner's history reads, also while Zero is pending. */ (count) => count + 1);
        }
        throw error;
      }
    },
    enabled: restEndpoints && !endpointResetting,
  });
  const endpointRefusal = restEndpoints && !endpointResetting && endpoints.error instanceof api.ApiRequestError && refusedAccess(endpoints.error)
    ? endpoints.error : undefined;
  if (endpointAnswer && (!sameOwnerAnswer || (endpointRevokedAt !== undefined && endpointResetting)
    || (!Array.isArray(replica) && endpointRefusal))) {
    setEndpointAnswer(undefined);
  } else if (Array.isArray(replica) && (sameOwnerAnswer?.rows !== replica || sameOwnerAnswer.source !== "zero")) {
    setEndpointAnswer({ key: endpointKey, rows: replica, source: "zero" });
  } else if (restEndpoints && !endpointResetting && endpoints.isSuccess && endpoints.data
    && (sameOwnerAnswer?.rows !== endpoints.data || sameOwnerAnswer.source !== "rest")) {
    setEndpointAnswer({ key: endpointKey, rows: endpoints.data, source: "rest" });
  }
  const visibleEndpoints = endpointResetting || endpointRefusal ? undefined : endpoints.data;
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
    [userId, endpointRevokedAt, endpointRefusal, refusals],
  );
  useEffect(/** Cancel only in-flight history requests; StrictMode cleanup leaves later clicks usable. */ () => () => {
    for (const controller of historyScope.requests) controller.abort();
    historyScope.requests.clear();
  }, [historyScope]);

  /** Read revoked history only for the current explicit owner request. */
  const listRevoked = useCallback(async () => {
    const controller = new AbortController();
    historyScope.requests.add(controller);
    try {
      const rows = await api.fetchEndpoints(controller.signal, true);
      controller.signal.throwIfAborted();
      return rows.filter(/** REST authenticates the owner; history contains only revoked rows. */ (row) => !!row.revokedAt);
    } finally {
      historyScope.requests.delete(controller);
    }
  }, [historyScope]);

  const heldEndpointData = !endpointRefusal && (endpointRevokedAt === undefined || !endpointResetting)
    ? sameOwnerAnswer?.rows : undefined;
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
