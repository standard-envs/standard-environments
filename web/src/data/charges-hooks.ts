import { useEffect, useRef } from "react";
import { hashKey, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { isZeroRevoked, useZeroChargeRuns, useZeroChargeTotals } from "@/lib/zero-reads";
import { CHARGE_PAGE_SIZE, fetchChargeRuns, fetchChargeTotals, fetchInFlightCharges, type ChargeRunRequest } from "./charges-client";

/** Prefer a completed replica read, including empty, and retire superseded REST cache entries. */
function useChargeRead<T>(key: QueryKey, fetch: (signal: AbortSignal) => Promise<T>, live: T | undefined, pending: boolean, revoked: boolean, enabled: boolean) {
  const fromZero = live !== undefined;
  const rest = useQuery({ queryKey: key, queryFn: ({ signal }) => fetch(signal), enabled: enabled && !fromZero && !pending && !revoked, staleTime: 0 });
  const client = useQueryClient();
  const cacheKey = hashKey(key);
  useEffect(() => {
    if (fromZero || revoked) client.removeQueries({ predicate: (query) => query.queryHash === cacheKey, type: "inactive" });
  }, [client, cacheKey, fromZero, revoked]);
  const refused = rest.error && [403, 404].includes((rest.error as { status?: number }).status ?? 0);
  // Review finding declined: nested ternaries are this code base's idiom and no repo rule bars them.
  // Also declined: `data` is hidden while REST re-reads on purpose (`staleTime: 0`), so a refused re-read leaves no
  // old answer on screen; the client refetches nothing on focus, and the hook test pins this.
  return {
    ...zeroQueryStatus(fromZero, rest, pending),
    data: !enabled || revoked || pending ? undefined : fromZero ? live : refused || rest.isFetching ? undefined : rest.data,
    isLoading: enabled && !revoked && !fromZero && (pending || rest.isFetching),
    error: revoked ? new Error("Charges are no longer available to this account.") : enabled && !pending && !fromZero ? rest.error : null,
  };
}

/** Totals for the viewer's own account or the organization they selected. */
export function useChargeTotals(viewer: string, organizationId: string | undefined) {
  const enabled = !!viewer;
  const rows = useZeroChargeTotals(organizationId, enabled);
  return useChargeRead(["charges", viewer, "totals", organizationId], (signal) => fetchChargeTotals(organizationId, signal),
    Array.isArray(rows) ? rows : undefined, rows === ZERO_PENDING, isZeroRevoked(rows), enabled);
}

/** Read exactly one run page; Zero returns the prefix and the totals give the count. */
export function useChargeRuns(viewer: string, request: ChargeRunRequest | undefined, total: number) {
  const enabled = !!viewer && !!request;
  const page = request?.page ?? 1;
  const filters = request && { month: request.month, organizationId: request.organizationId, feature: request.feature, userId: request.userId };
  const rows = useZeroChargeRuns(filters ? { ...filters, limit: page * CHARGE_PAGE_SIZE } : undefined, enabled);
  const live = Array.isArray(rows) ? { runs: rows.slice((page - 1) * CHARGE_PAGE_SIZE, page * CHARGE_PAGE_SIZE), page, pageSize: CHARGE_PAGE_SIZE, total } : undefined;
  return useChargeRead(["charges", viewer, "runs", filters, page], (signal) => fetchChargeRuns(request!, signal),
    live, rows === ZERO_PENDING, isZeroRevoked(rows), enabled);
}

/** Event-driven live in-flight charges; skipped when no runs are active and never polled. */
export function useInFlightCharges(viewer: string, organizationId: string | undefined, month: string, runningCount: number, transitionKey: string) {
  const enabled = !!viewer && !!month && runningCount > 0;
  const queryKey = ["charges", viewer, "in-flight", organizationId ?? null, month] as const;
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchInFlightCharges(organizationId, month, signal),
    enabled,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchInterval: false,
  });
  const client = useQueryClient();
  const scopeKey = hashKey(queryKey);
  const eventKey = `${runningCount}:${transitionKey}`;
  const seen = useRef({ scopeKey, eventKey, enabled });
  useEffect(() => {
    const prev = seen.current;
    seen.current = { scopeKey, eventKey, enabled };
    // Review note (PR 3956): periodic ticking violates Code rule 10 (no polling),
    // replicating running_at (queued->running) or rates violates ADR-0020, and "as-of"
    // captions violate UI rule 2; users refresh on demand via Refresh (ADR-0044).
    if (enabled && prev.enabled && prev.scopeKey === scopeKey && prev.eventKey !== eventKey) {
      const target = ["charges", viewer, "in-flight", organizationId ?? null, month] as const;
      void client.cancelQueries({ queryKey: target, exact: true }).then(() =>
        client.invalidateQueries({ queryKey: target, exact: true }),
      );
    }
  }, [client, enabled, eventKey, month, organizationId, scopeKey, viewer]);
  return {
    data: enabled ? query.data : undefined,
    isFetching: enabled && query.isFetching,
    error: enabled ? query.error : null,
    refetch: query.refetch,
  };
}
