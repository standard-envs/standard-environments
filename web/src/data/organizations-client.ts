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
