"use client";

import type { Zero } from "@rocicorp/zero";

import type { Schema } from "../../../services/zero/src/schema";
import { queries } from "../../../services/zero/src/queries";
import { ZERO_PENDING, ZERO_QUERY_TTL } from "./zero-connection";
import type { ZeroFileView as FileView } from "./zero-dataset-facets";
import { useZeroRows, type ZeroBillingOrganization } from "./zero-reads";

/** One pending invitation to a billing organization; its email reaches the organization's members and the invited account. */
export type ZeroBillingInvitation = { invitationId: string; organizationId: string; email: string; role: string; invitedBy: string; createdAt: number };
/** One invitation to the viewer's own email, with the organization that sent it and the sender's name. */
export type ZeroReceivedInvitation = ZeroBillingInvitation & { organization?: ZeroBillingOrganization | null; inviter?: { displayName?: string | null } | null };

/** The invitations sent to the viewer's own email, live. */
const openReceivedInvitations = (zero: Zero<Schema>) => zero.materialize(queries.billingOrganizations.received({}), { ttl: ZERO_QUERY_TTL }) as FileView;
/** An invitation row unchanged; the page maps it to its shape. */
const pickReceivedInvitation = (row: ZeroReceivedInvitation) => row;
/** The invitations the viewer can accept; an empty list is an answer. */
export function useZeroReceivedInvitations(enabled: boolean): ZeroReceivedInvitation[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  return useZeroRows<ZeroReceivedInvitation>("billing-organizations-received", openReceivedInvitations, pickReceivedInvitation, enabled, { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "billingOrganizations.received" });
}
