import { useEffect } from "react";
import { hashKey, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { isZeroRevoked, useZeroOrganizationBalance, type ZeroOrganizationBalance } from "@/lib/zero-reads";
import { fetchOrganizationBalance, type OrganizationBalance } from "./billing-client";

/** Query key for one viewer's REST balance fallback on one organization. */
export function organizationBalanceQueryKey(viewer: string, organizationId: string | undefined) {
  return ["charges", viewer, "balance", organizationId] as const;
}

/** Check whether a Zero balance answer is a live row rather than pending or revoked. */
function isBalanceRow(value: unknown): value is ZeroOrganizationBalance {
  return typeof value === "object" && value !== null && "balanceCents" in value;
}

/** Read one personal or shared organization's live balance from Zero with REST fallback and zero polling. */
export function useOrganizationBalance(viewer: string, organizationId: string | undefined) {
  const enabled = !!viewer && !!organizationId;
  const live = useZeroOrganizationBalance(organizationId, enabled);
  const fromZero = isBalanceRow(live);
  const pending = enabled && live === ZERO_PENDING;
  const revoked = enabled && isZeroRevoked(live);
  const queryKey = organizationBalanceQueryKey(viewer, organizationId);
  const rest = useQuery<OrganizationBalance>({
    queryKey,
    queryFn: /** Fetch the owner-only balance over REST when Zero cannot answer. */ ({ signal }) =>
      fetchOrganizationBalance(organizationId!, signal),
    enabled: enabled && !fromZero && !pending && !revoked,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchInterval: false,
  });
  const client = useQueryClient();
  const cacheKey = hashKey(queryKey);
  useEffect(/** Drop superseded REST cache entries once Zero answers or revokes access. */ () => {
    if (fromZero || revoked) {
      client.removeQueries({ predicate: /** Match only this balance cache key. */ (query) => query.queryHash === cacheKey, type: "inactive" });
    }
  }, [client, cacheKey, fromZero, revoked]);
  const refused = rest.error && [403, 404].includes((rest.error as { status?: number }).status ?? 0);
  return {
    ...zeroQueryStatus(fromZero, rest, pending),
    data: !enabled || revoked || pending ? undefined : fromZero ? live : refused || rest.isFetching ? undefined : rest.data,
    isLoading: enabled && !revoked && !fromZero && (pending || rest.isFetching),
    error: revoked
      ? new Error("Balance is no longer available to this account.")
      : enabled && !pending && !fromZero
        ? rest.error
        : null,
  };
}

/** Refresh a REST-backed organization balance once after Checkout confirmation settles. */
export function invalidateOrganizationBalance(client: QueryClient, viewer: string, organizationId: string) {
  return client.invalidateQueries({ queryKey: organizationBalanceQueryKey(viewer, organizationId), exact: true });
}
