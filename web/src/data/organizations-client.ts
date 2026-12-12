import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { detailMessage } from "./request-detail";

const roleSchema = z.enum(["owner", "member"]);

/** `OrganizationRead` as `routers/organizations.py` returns it. */
const organizationWireSchema = z.object({
  organization_id: z.string(),
  name: z.string(),
  kind: z.enum(["personal", "shared", "internal"]),
  role: roleSchema.nullable(),
});

/** `ReceivedInvitationRead`: an invitation the caller can accept or decline, and who sent it. */
const receivedWireSchema = z.object({
  invitation_id: z.string(),
  organization_id: z.string(),
  organization_name: z.string(),
  invited_by_name: z.string().nullable(),
  role: roleSchema,
});

/** `OrganizationMemberRead`: a member by name, never by email. */
const memberWireSchema = z.object({ user_id: z.string(), display_name: z.string().nullable(), role: roleSchema });

/** `OrganizationInvitationRead`: a pending invitation as the organization's members see it. */
const invitationWireSchema = z.object({ invitation_id: z.string(), email: z.string(), role: roleSchema });

export type BillingRole = z.infer<typeof roleSchema>;
export type BillingKind = z.infer<typeof organizationWireSchema>["kind"];

export interface BillingOrganization {
  readonly organizationId: string;
  readonly name: string;
  readonly kind: BillingKind;
  /** The caller's role; null for an admin or dev with no member row in the internal organization. */
  readonly role: BillingRole | null;
}

export interface ReceivedInvitation {
  readonly invitationId: string;
  readonly organizationId: string;
  readonly organizationName: string;
  /** Who sent it, by display name; null when they have none. */
  readonly invitedByName: string | null;
  readonly role: BillingRole;
}

export interface BillingOrganizations {
  readonly organizations: readonly BillingOrganization[];
  /** Invitations sent to the caller's stored email. */
  readonly invitations: readonly ReceivedInvitation[];
}

export interface BillingMember {
  readonly userId: string;
  readonly displayName: string | null;
  readonly role: BillingRole;
}

export interface BillingInvitation {
  readonly invitationId: string;
  readonly email: string;
  readonly role: BillingRole;
}

export interface BillingMembers {
  readonly members: readonly BillingMember[];
  readonly invitations: readonly BillingInvitation[];
}

/** A refused organization request, carrying the API's `detail` message. */
export class OrganizationRequestError extends Error {
  /** Keeps the status beside the message. */
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "OrganizationRequestError";
  }
}

/** The API's snake_case organization, as the page's camelCase one. */
function organizationFromWire(wire: z.infer<typeof organizationWireSchema>): BillingOrganization {
  return { organizationId: wire.organization_id, name: wire.name, kind: wire.kind, role: wire.role };
}

/** The API's snake_case invitation, as the page's camelCase one. */
function invitationFromWire(wire: z.infer<typeof invitationWireSchema>): BillingInvitation {
  return { invitationId: wire.invitation_id, email: wire.email, role: wire.role };
}

/** One call under `/organizations`; a refusal throws `OrganizationRequestError` with the API's detail. */
async function organizationsRequest(path: string, init: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/organizations${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    const message = detailMessage(payload) ?? `Organization request failed with HTTP ${result.status}`;
    throw new OrganizationRequestError(message, result.status);
  }
  return payload;
}

/** A JSON request body for `organizationsRequest`. */
function json(method: string, body: unknown): RequestInit {
  return { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) };
}

/** The caller's organizations, and the invitations they can accept. */
export async function fetchBillingOrganizations(signal?: AbortSignal): Promise<BillingOrganizations> {
  const wire = z
    .object({ organizations: z.array(organizationWireSchema), invitations: z.array(receivedWireSchema) })
    .parse(await organizationsRequest("", { signal }));
  return {
    organizations: wire.organizations.map(organizationFromWire),
    invitations: wire.invitations.map((each) => ({
      invitationId: each.invitation_id,
      organizationId: each.organization_id,
      organizationName: each.organization_name,
      invitedByName: each.invited_by_name,
      role: each.role,
    })),
  };
}

/** One organization's members and pending invitations; a non-member gets a 404. */
export async function fetchBillingMembers(organizationId: string, signal?: AbortSignal): Promise<BillingMembers> {
  const wire = z
    .object({ members: z.array(memberWireSchema), invitations: z.array(invitationWireSchema) })
    .parse(await organizationsRequest(`/${encodeURIComponent(organizationId)}/members`, { signal }));
  return {
    members: wire.members.map((each) => ({ userId: each.user_id, displayName: each.display_name, role: each.role })),
    invitations: wire.invitations.map(invitationFromWire),
  };
}

/** Creates a shared organization the caller owns. */
export async function createBillingOrganization(name: string): Promise<BillingOrganization> {
  return organizationFromWire(organizationWireSchema.parse(await organizationsRequest("", json("POST", { name }))));
}

/** Invites an email to join in a role. */
export async function inviteToOrganization(organizationId: string, email: string, role: BillingRole): Promise<BillingInvitation> {
  const path = `/${encodeURIComponent(organizationId)}/invitations`;
  return invitationFromWire(invitationWireSchema.parse(await organizationsRequest(path, json("POST", { email, role }))));
}

/** Withdraws a pending invitation. */
export async function withdrawInvitation(organizationId: string, invitationId: string): Promise<void> {
  await organizationsRequest(`/${encodeURIComponent(organizationId)}/invitations/${encodeURIComponent(invitationId)}`, { method: "DELETE" });
}

/** Joins the organization an invitation names. */
export async function acceptInvitation(invitationId: string): Promise<BillingOrganization> {
  const path = `/invitations/${encodeURIComponent(invitationId)}/accept`;
  return organizationFromWire(organizationWireSchema.parse(await organizationsRequest(path, { method: "POST" })));
}

/** Turns down an invitation; nothing is joined. */
export async function declineInvitation(invitationId: string): Promise<void> {
  await organizationsRequest(`/invitations/${encodeURIComponent(invitationId)}/decline`, { method: "POST" });
}

/** Makes a member an owner or a plain member. */
export async function setMemberRole(organizationId: string, userId: string, role: BillingRole): Promise<void> {
  await organizationsRequest(`/${encodeURIComponent(organizationId)}/members/${encodeURIComponent(userId)}`, json("PUT", { role }));
}

/** Removes a member, or leaves when *userId* is the caller's own. */
export async function removeOrganizationMember(organizationId: string, userId: string): Promise<void> {
  await organizationsRequest(`/${encodeURIComponent(organizationId)}/members/${encodeURIComponent(userId)}`, { method: "DELETE" });
}
