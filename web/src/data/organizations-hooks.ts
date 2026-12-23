import { useQuery } from "@tanstack/react-query";

import {
  fetchBillingOrganizations,
  type BillingKind,
  type BillingOrganizations,
  type BillingRole,
} from "./organizations-client";

import { applyPending, useExpiredWrites, usePendingWrites, type PendingWrite } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  useZeroReceivedInvitations,
  useZeroUsableOrganizations,
  type ZeroBillingOrganization,
  type ZeroReceivedInvitation,
} from "@/lib/zero-reads";

/** Query keys for an account's organizations and their member lists. */
export const billingOrganizationKeys = {
  own: (userId: string) => ["billing-organizations", userId] as const,
  members: (organizationId: string) => ["billing-organizations", "members", organizationId] as const,
};

/** The pending-write key for one account's organization list. */
export const listKey = (userId: string) => `billing-organizations:${userId}`;

/** A stored role as the page's role, or null for none. */
const roleOf = (role: string | undefined): BillingRole | null => (role === "owner" || role === "member" ? role : null);

/** The rows shown: the replica's, or REST's once a write outlives its shot, with the live writes and the expired ones REST has not yet outranked laid over them. */
function shownRows<T>(replica: T | undefined, rest: { isSuccess: boolean; isFetching: boolean; data?: T },
  held: readonly PendingWrite<T | undefined>[], writes: readonly PendingWrite<T | undefined>[]): T | undefined {
  const fresh = rest.isSuccess && !rest.isFetching ? rest.data : undefined;
  const base = held.length ? (fresh ?? replica ?? rest.data) : (replica ?? rest.data);
  // An expired write's answer stays until REST answers, so the rows never drop back to the stale replica while it reads.
  return applyPending(base, held.length && fresh === undefined ? [...held, ...writes] : writes);
}

/** The page's organizations from the replica: the viewer's own member row decides the role. */
export function billingFromZero(
  usable: readonly ZeroBillingOrganization[],
  received: readonly ZeroReceivedInvitation[],
  viewerId: string,
): BillingOrganizations {
  return {
    organizations: usable.map(/** One organization with the viewer's role in it. */ (org) => ({
      organizationId: org.organizationId,
      name: org.name,
      kind: org.kind as BillingKind,
      role: roleOf(org.members?.find(/** The viewer's own row. */ (member) => member.userId === viewerId)?.role),
    })),
    invitations: received.flatMap(/** An invitation whose organization the replica carries. */ (each) => each.organization
      ? [{ invitationId: each.invitationId, organizationId: each.organizationId, organizationName: each.organization.name,
        invitedByName: each.inviter?.displayName ?? null, role: roleOf(each.role) ?? "member" }]
      : []),
  };
}

/** The account's organizations and the invitations it can accept: the replica answers, REST only when it cannot. */
export function useBillingOrganizations(userId: string, email?: string | null) {
  const enabled = !!userId;
  // The browser can run `received` only with the session's email; without one, REST answers the whole list.
  const usable = useZeroUsableOrganizations(enabled && !!email);
  const received = useZeroReceivedInvitations(enabled && !!email);
  const fromZero = Array.isArray(usable) && Array.isArray(received);
  const zeroPending = enabled && [usable, received].some(/** Any read still starting. */ (rows) => rows === ZERO_PENDING);
  const replica = fromZero ? billingFromZero(usable, received, userId) : undefined;
  // A write's answer is shown instead of the replica's rows until the replica lists it; after its one shot, REST answers.
  const held = useExpiredWrites<BillingOrganizations | undefined>(listKey(userId), replica);
  const expired = held.length > 0;
  const writes = usePendingWrites<BillingOrganizations | undefined>(listKey(userId), replica);
  const rest = useQuery({
    queryKey: billingOrganizationKeys.own(userId),
    queryFn: /** REST answers when the replica cannot or a write outlives its one shot. */ ({ signal }) => fetchBillingOrganizations(signal),
    enabled: enabled && ((!fromZero && !zeroPending) || expired),
  });
  const data = shownRows(replica, rest, held, writes);
  return expired
    ? { ...rest, data }
    : { ...rest, ...(fromZero ? zeroQueryStatus(true, rest) : zeroQueryStatus(false, rest, zeroPending)), data };
}
