import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  acceptInvitation,
  createBillingOrganization,
  declineInvitation,
  fetchBillingMembers,
  fetchBillingOrganizations,
  inviteToOrganization,
  removeOrganizationMember,
  setMemberRole,
  withdrawInvitation,
  type BillingInvitation,
  type BillingKind,
  type BillingMembers,
  type BillingOrganization,
  type BillingOrganizations,
  type BillingRole,
} from "./organizations-client";

import { addPendingWrite, applyPending, nextWriteSequence, useExpiredWrites, usePendingWrites, type PendingWrite } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  isZeroRevoked,
  useZeroOrganizationDetail,
  useZeroOrganizationInvitations,
  useZeroReceivedInvitations,
  useZeroUsableOrganizations,
  type ZeroBillingDetail,
  type ZeroBillingInvitation,
  type ZeroBillingOrganization,
  type ZeroReceivedInvitation,
} from "@/lib/zero-reads";
import { useZeroRestQuery } from "@/lib/zero-revocation-gate";

export const billingOrganizationKeys = {
  own: (userId: string) => ["billing-organizations", userId] as const,
  members: (organizationId: string) => ["billing-organizations", "members", organizationId] as const,
};

/** The pending-write key for one account's organization list. */
const listKey = (userId: string) => `billing-organizations:${userId}`;
/** The pending-write key for one organization's members and invitations. */
const membersKey = (organizationId: string) => `billing-members:${organizationId}`;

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

/** One organization's members, by name, and its pending invitations, with their email, from the replica. */
export function membersFromZero(detail: ZeroBillingDetail, invitations: readonly ZeroBillingInvitation[]): BillingMembers {
  return {
    members: (detail.members ?? []).map(/** One member by name. */ (member) => ({
      userId: member.userId, displayName: member.user?.displayName ?? null, role: roleOf(member.role) ?? "member",
    })),
    invitations: invitations.map(/** One pending invitation. */ (each) => ({
      invitationId: each.invitationId, email: each.email, role: roleOf(each.role) ?? "member",
    })),
  };
}

/** Whether a replica read is a row, not a wait or a revocation marker. */
const isRow = (read: unknown): read is ZeroBillingDetail => typeof read === "object" && read !== null && "organizationId" in read;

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

/** One organization's members and pending invitations; *enabled* is false for the ones whose list the API refuses. */
export function useBillingMembers(organizationId: string, enabled: boolean) {
  const detail = useZeroOrganizationDetail(organizationId, enabled);
  const invitations = useZeroOrganizationInvitations(organizationId, enabled);
  const reads = [detail, invitations];
  const replica = isRow(detail) && Array.isArray(invitations) ? membersFromZero(detail, invitations) : undefined;
  const fromZero = replica !== undefined;
  // Review finding (the later of two withdrawals is dropped), shown invalid: an empty `invitations` is an answer, so that read is only ever
  // withdrawn with the whole replica, and `detail` then gives the same time.
  const revokedAt = enabled ? reads.find(isZeroRevoked)?.zeroReadRevokedAt : undefined;
  // REST answers both lists, so once either read needs it the other's wait is not waited out.
  const zeroPending = enabled && revokedAt === undefined && reads.includes(ZERO_PENDING) && !reads.includes(undefined);
  const queryKey = billingOrganizationKeys.members(organizationId);
  const held = useExpiredWrites<BillingMembers | undefined>(membersKey(organizationId), replica);
  const expired = held.length > 0;
  const writes = usePendingWrites<BillingMembers | undefined>(membersKey(organizationId), replica);
  const { rest, gate } = useZeroRestQuery({
    queryKey,
    queryFn: /** REST answers when the replica cannot or a write outlives its one shot. */ ({ signal }) => fetchBillingMembers(organizationId, signal),
  }, { enabled, fromZero, fallback: (!fromZero && !zeroPending) || expired, revokedAt });
  const visibleRest = gate.maskCachedData ? { ...rest, data: undefined } : rest;
  const data = gate.refusalError || (gate.maskCachedData && !fromZero) ? undefined : shownRows(replica, visibleRest, held, writes);
  const pending = zeroPending || (gate.awaitingFreshRest && !fromZero);
  return expired
    ? { ...rest, data }
    : { ...rest, ...(fromZero && !gate.refusalError ? zeroQueryStatus(true, rest) : zeroQueryStatus(false, rest, pending)), data };
}

/** Keep one answered write over the rows shown until *read* gives the value it *set*, or gives another value than the first one seen after its shot ends. */
function remember<T>(key: string, subject: string, sequence: number | undefined, apply: (base: T) => T, read: (replica: unknown) => unknown, set: unknown) {
  addPendingWrite<T>(key, {
    subject, sequence, apply,
    matches: /** The replica shows the value the write set. */ (replica) => read(replica) === set,
    supersedes: /** The one value this write changed has moved to another. */ (previous, replica) => replica !== undefined && read(previous) !== read(replica),
  });
}

/** The organizations with *org* added (or replaced) and, for an accepted invitation, that invitation dropped. */
function withOrganization(base: BillingOrganizations | undefined, org: BillingOrganization, invitationId?: string): BillingOrganizations {
  const rest = (base?.organizations ?? []).filter(/** The other organizations. */ (each) => each.organizationId !== org.organizationId);
  return {
    organizations: [...rest, org],
    invitations: (base?.invitations ?? []).filter(/** The invitations still open. */ (each) => each.invitationId !== invitationId),
  };
}

/** The organizations with *organizationId* removed, or its role set to *role* when one is given. */
function withoutOrganization(base: BillingOrganizations | undefined, organizationId: string, role?: BillingRole): BillingOrganizations | undefined {
  if (!base) return base;
  return {
    ...base,
    organizations: role
      ? base.organizations.map(/** The organization whose role changed. */ (each) => (each.organizationId === organizationId ? { ...each, role } : each))
      : base.organizations.filter(/** The organizations still joined. */ (each) => each.organizationId !== organizationId),
  };
}

/** The members with *member* given *role*, or removed when no role is given. */
function withMemberRole(members: BillingMembers["members"], member: string, role?: BillingRole): BillingMembers["members"] {
  if (!role) return members.filter(/** The members still listed. */ (each) => each.userId !== member);
  return members.map(/** The member whose role changed. */ (each) => (each.userId === member ? { ...each, role } : each));
}

/** The members with *invitation* added or, when only an id is given, dropped; *member* removed, or given *role*. */
function withMembers(
  base: BillingMembers | undefined,
  change: { invitation?: BillingInvitation; withdrawn?: string; member?: string; role?: BillingRole },
): BillingMembers | undefined {
  if (!base) return base;
  return {
    members: change.member ? withMemberRole(base.members, change.member, change.role) : base.members,
    invitations: [
      ...base.invitations.filter(/** The invitations still pending. */ (each) => each.invitationId !== change.withdrawn && each.invitationId !== change.invitation?.invitationId),
      ...(change.invitation ? [change.invitation] : []),
    ],
  };
}

/** Whether the replica's organizations list *organizationId*; undefined until a replica answers, so a wait never reads as an absence. */
const listsOrganization = (replica: unknown, organizationId: string) =>
  (replica as BillingOrganizations | undefined)?.organizations.some(/** The organization sought. */ (each) => each.organizationId === organizationId);

/** Whether the replica's invitations, received or an organization's, list *invitationId*; undefined until a replica answers. */
const listsInvitation = (replica: unknown, invitationId: string) =>
  (replica as { invitations: readonly { invitationId: string }[] } | undefined)?.invitations.some(/** The invitation sought. */ (each) => each.invitationId === invitationId);

/** Whether the replica's members list *userId*; undefined until a replica answers. */
const listsMember = (replica: unknown, userId: string) =>
  (replica as BillingMembers | undefined)?.members.some(/** The member sought. */ (each) => each.userId === userId);

/** The role the replica gives *userId* among an organization's members, null when it lists none; undefined until a replica answers. */
function memberRoleIn(replica: unknown, userId: string) {
  const members = (replica as BillingMembers | undefined)?.members;
  return members && (members.find(/** The member sought. */ (each) => each.userId === userId)?.role ?? null);
}

/** The viewer's role the replica gives in *organizationId*, null when it lists none; undefined until a replica answers. */
function viewerRoleIn(replica: unknown, organizationId: string) {
  const organizations = (replica as BillingOrganizations | undefined)?.organizations;
  return organizations && (organizations.find(/** The organization sought. */ (each) => each.organizationId === organizationId)?.role ?? null);
}

/** Every organization change: run it, keep its answer over the replica until it lands, then refresh. */
export function useBillingChanges(userId: string) {
  const queryClient = useQueryClient();
  const refreshList = /** Re-read this account's organizations after a write. */ () => queryClient.invalidateQueries({ queryKey: billingOrganizationKeys.own(userId) });
  const refreshMembers = /** Re-read one organization's members after a write. */ (organizationId: string) =>
    queryClient.invalidateQueries({ queryKey: billingOrganizationKeys.members(organizationId) });
  /** The request's start order, so a late answer cannot win. */
  const start = () => ({ sequence: nextWriteSequence() });
  return {
    create: useMutation({
      mutationFn: /** Create the shared organization through REST. */ (name: string) => createBillingOrganization(name),
      onMutate: start,
      onSuccess: /** Keep the new organization until the replica lists it. */ (org, _name, context) => {
        remember<BillingOrganizations | undefined>(listKey(userId), `org:${org.organizationId}`, context?.sequence,
          /** Add the organization. */ (base) => withOrganization(base, org), /** Whether the replica lists it. */ (replica) => listsOrganization(replica, org.organizationId), true);
        refreshList();
      },
    }),
    accept: useMutation({
      mutationFn: /** Join through REST. */ (invitationId: string) => acceptInvitation(invitationId),
      onMutate: start,
      onSuccess: /** Keep the joined organization, and the invitation gone, until the replica agrees. */ (org, invitationId, context) => {
        remember<BillingOrganizations | undefined>(listKey(userId), `org:${org.organizationId}`, context?.sequence,
          /** Add the organization and drop the invitation. */ (base) => withOrganization(base, org, invitationId),
          /** Whether the replica lists the organization and no longer the invitation. */ (replica) => listsOrganization(replica, org.organizationId) && !listsInvitation(replica, invitationId), true);
        refreshList();
      },
    }),
    decline: useMutation({
      mutationFn: /** Turn the invitation down through REST. */ (invitationId: string) => declineInvitation(invitationId),
      onMutate: start,
      onSuccess: /** Keep the invitation gone until the replica agrees. */ (_none, invitationId, context) => {
        remember<BillingOrganizations | undefined>(listKey(userId), `invitation:${invitationId}`, context?.sequence,
          /** Drop the invitation. */ (base) => base && { ...base, invitations: base.invitations.filter(/** The invitations still open. */ (each) => each.invitationId !== invitationId) },
          /** Whether the replica lists it. */ (replica) => listsInvitation(replica, invitationId), false);
        refreshList();
      },
    }),
    invite: useMutation({
      mutationFn: /** Invite the email through REST. */ ({ organizationId, email, role }: { organizationId: string; email: string; role: BillingRole }) =>
        inviteToOrganization(organizationId, email, role),
      onMutate: start,
      onSuccess: /** Keep the pending invitation until the replica lists it. */ (invitation, { organizationId }, context) => {
        remember<BillingMembers | undefined>(membersKey(organizationId), `invitation:${invitation.invitationId}`, context?.sequence,
          /** Add the invitation. */ (base) => withMembers(base, { invitation }),
          /** Whether the replica lists it. */ (replica) => listsInvitation(replica, invitation.invitationId), true);
        refreshMembers(organizationId);
      },
    }),
    withdraw: useMutation({
      mutationFn: /** Withdraw the invitation through REST. */ ({ organizationId, invitationId }: { organizationId: string; invitationId: string }) =>
        withdrawInvitation(organizationId, invitationId),
      onMutate: start,
      onSuccess: /** Keep the invitation gone until the replica agrees. */ (_none, { organizationId, invitationId }, context) => {
        remember<BillingMembers | undefined>(membersKey(organizationId), `invitation:${invitationId}`, context?.sequence,
          /** Drop the invitation. */ (base) => withMembers(base, { withdrawn: invitationId }),
          /** Whether the replica lists it. */ (replica) => listsInvitation(replica, invitationId), false);
        refreshMembers(organizationId);
      },
    }),
    setRole: useMutation({
      mutationFn: /** Change the role through REST. */ ({ organizationId, userId: member, role }: { organizationId: string; userId: string; role: BillingRole }) =>
        setMemberRole(organizationId, member, role),
      onMutate: start,
      onSuccess: /** Keep the new role until the replica shows it. */ (_none, { organizationId, userId: member, role }, context) => {
        remember<BillingMembers | undefined>(membersKey(organizationId), `member:${member}`, context?.sequence,
          /** Set the role. */ (base) => withMembers(base, { member, role }),
          /** The role the replica gives the member. */ (replica) => memberRoleIn(replica, member), role);
        if (member === userId) {
          remember<BillingOrganizations | undefined>(listKey(userId), `role:${organizationId}`, context?.sequence,
            /** Set the viewer's own role. */ (base) => withoutOrganization(base, organizationId, role),
            /** The role the replica gives the viewer. */ (replica) => viewerRoleIn(replica, organizationId), role);
          refreshList();
        }
        refreshMembers(organizationId);
      },
    }),
    removeMember: useMutation({
      mutationFn: /** Remove the member, or leave, through REST. */ ({ organizationId, userId: member }: { organizationId: string; userId: string }) =>
        removeOrganizationMember(organizationId, member),
      onMutate: start,
      onSuccess: /** Keep the member, or the organization one left, gone until the replica agrees. */ (_none, { organizationId, userId: member }, context) => {
        if (member === userId) {
          remember<BillingOrganizations | undefined>(listKey(userId), `org:${organizationId}`, context?.sequence,
            /** Drop the organization one left. */ (base) => withoutOrganization(base, organizationId),
            /** Whether the replica lists it. */ (replica) => listsOrganization(replica, organizationId), false);
          refreshList();
        } else {
          remember<BillingMembers | undefined>(membersKey(organizationId), `member:${member}`, context?.sequence,
            /** Drop the member. */ (base) => withMembers(base, { member }),
            /** Whether the replica lists them. */ (replica) => listsMember(replica, member), false);
        }
        refreshMembers(organizationId);
      },
    }),
  };
}
