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

/** Orders REST endpoint reads against the complete Zero answers each observer committed. */
let endpointReadOrder = 0;
/** When each refused list read began; the shared query error carries it to every observer. */
const refusedListReads = new WeakMap<Error, number>();

/** Read the live endpoint list, stamping a refusal with the order its read began in. */
async function readEndpointList({ signal }: { signal: AbortSignal }) {
  const began = ++endpointReadOrder;
  try {
    return await api.fetchEndpoints(signal);
  } catch (error) {
    if (error instanceof api.ApiRequestError && refusedAccess(error)) refusedListReads.set(error, began);
    throw error;
  }
}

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
  const committedSource = useRef({ key: endpointKey, zeroAnswered: 0, zeroLive: false });
  // Review, shown invalid: each observer reads its own materialized Zero view (`zero-reads.tsx`), so its held
  // rows are as new as its own view's answer; there is no one shared transition to stamp.
  useLayoutEffect(/** Order committed complete Zero answers, which outrank REST reads begun before them. */ () => {
    const zeroLive = Array.isArray(replica);
    const prior = committedSource.current.key === endpointKey ? committedSource.current.zeroAnswered : 0;
    committedSource.current = { key: endpointKey, zeroAnswered: zeroLive ? ++endpointReadOrder : prior, zeroLive };
  }, [endpointKey, replica]);
  const [refusal, setRefusal] = useState<Error>();

  const [endpointAnswer, setEndpointAnswer] = useState<EndpointAnswer>();
  const sameOwnerAnswer = endpointAnswer?.key === endpointKey ? endpointAnswer : undefined;
  const endpointBoundary = endpointRevokedAt
    ?? (replica === undefined && sameOwnerAnswer?.source === "zero" ? sameOwnerAnswer : undefined);
  const [clearedEndpointCache, setClearedEndpointCache] = useState<{ key: typeof endpointKey; boundary: typeof endpointBoundary }>();
  const endpointResetting = endpointBoundary !== undefined
    && (clearedEndpointCache?.key !== endpointKey || clearedEndpointCache.boundary !== endpointBoundary);
  // REST listens to endpoint changes only while Zero cannot answer this owner.
  useLiveSubjects([restEndpoints && liveSubject.endpoints(userId)], endpointKey);
  const endpoints = useQuery({ queryKey: endpointKey, queryFn: readEndpointList, enabled: restEndpoints && !endpointResetting });
  useLayoutEffect(/** Every observer withdraws on a refused read its own Zero answers have not outrun. */ () => {
    const began = endpoints.error ? refusedListReads.get(endpoints.error) : undefined;
    if (began === undefined || began < committedSource.current.zeroAnswered) return;
    setEndpointAnswer(/** A refused owner answer cannot return during a retry. */ (current) => current?.key === endpointKey ? undefined : current);
    setRefusal(endpoints.error!);
  }, [endpointKey, endpoints.error]);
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
    [userId, endpointRevokedAt, endpointRefusal, refusal],
  );
  useEffect(/** Cancel only in-flight history requests; StrictMode cleanup leaves later clicks usable. */ () => () => {
    for (const controller of historyScope.requests) controller.abort();
    historyScope.requests.clear();
  }, [historyScope]);

  /** Read revoked history only for the current explicit owner request. */
  const listRevoked = useCallback(async () => {
    const controller = new AbortController();
    historyScope.requests.add(controller);
    const began = ++endpointReadOrder;
    try {
      const rows = await api.fetchEndpoints(controller.signal, true);
      controller.signal.throwIfAborted();
      return rows.filter(/** REST authenticates the owner; history contains only revoked rows. */ (row) => !!row.revokedAt);
    } catch (error) {
      // History is the list route: while Zero has not answered, its 403 is the list's refusal for every observer.
      // Review: a 401 withdraws nothing on purpose. App-wide, only a 403 drops read rows (`query-client.ts`).
      const { zeroAnswered, zeroLive } = committedSource.current;
      if (!controller.signal.aborted && error instanceof api.ApiRequestError && refusedAccess(error) && !zeroLive && began > zeroAnswered) {
        refusedListReads.set(error, began);
        await queryClient.cancelQueries({ queryKey: endpointKey, exact: true });
        queryClient.getQueryCache().find({ queryKey: endpointKey, exact: true })
          ?.setState({ data: undefined, dataUpdatedAt: 0, error, errorUpdatedAt: Date.now(), status: "error" });
      }
      throw error;
    } finally {
      historyScope.requests.delete(controller);
    }
  }, [historyScope, endpointKey, queryClient]);

  const heldEndpointData = !endpointRefusal && (endpointRevokedAt === undefined || !endpointResetting)
    ? sameOwnerAnswer?.rows : undefined;
  const restEndpointData = restEndpoints ? visibleEndpoints ?? heldEndpointData : heldEndpointData;
  // Review, shown invalid: a live Zero answer carries its own authority (withdrawal arrives as `zeroReadRevokedAt`),
  // so a REST refusal read for another observer does not hide it, as on main.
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
