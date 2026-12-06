"use client";

import { useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import { accessFailure } from "@/lib/benchmark-query";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { isZeroRevoked, useZeroHarnessCatalog } from "@/lib/zero-reads";
import { agentCatalogFromWire, fetchAgentCatalog } from "./agent-catalog-client";

/** A signed-in display catalog; REST reads the stored row only if Zero cannot answer. */
export function useAgentCatalog(userId: string, enabled = true) {
  const active = enabled && Boolean(userId);
  const zero = useZeroHarnessCatalog(active);
  const pending = zero === ZERO_PENDING;
  const revoked = isZeroRevoked(zero);
  const fromZero = useMemo(/** Decode a complete replica row using the REST wire contract. */ () => {
    if (!zero || zero === ZERO_PENDING || isZeroRevoked(zero)) return undefined;
    try { return agentCatalogFromWire(zero.catalog); } catch { return undefined; }
  }, [zero]);
  const fallback = active && !pending && !revoked && fromZero === undefined;
  const rest = useQuery({
    queryKey: ["agent-catalog", userId],
    queryFn: /** Read the stored catalog when no replica can answer. */ ({ signal }) => fetchAgentCatalog(signal),
    staleTime: 60_000,
    enabled: fallback,
  });
  const retry = fallback ? rest.refetch : /** Do not refetch a held or refused replica. */ () => Promise.resolve(rest);
  if (!active || pending) return { ...rest, data: undefined, error: null, isError: false,
    isPending: active && pending, isLoading: active && pending, isFetching: false,
    refetch: retry, canRetry: false };
  if (revoked) return { ...rest, data: undefined, error: new Error("Harness catalog access is unavailable"),
    isError: true, isPending: false, isLoading: false, isFetching: false, refetch: retry, canRetry: false };
  if (fromZero !== undefined) return { ...rest, ...zeroQueryStatus(true, rest), data: fromZero,
    isFetching: false, refetch: retry, canRetry: false };
  const missing = !!rest.error && "status" in rest.error && rest.error.status === 503;
  return { ...rest, data: accessFailure(rest.error) || missing ? undefined : rest.data, canRetry: true };
}
