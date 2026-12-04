import { z } from "zod";

import { ROLES, type Role } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";
import { redirectOnReauthRequired } from "@/lib/reauth";
import { detailMessage } from "./request-detail";

/** `PeopleRead` as `routers/people.py` returns it. */
const personWireSchema = z.object({
  user_id: z.string(),
  display_name: z.string().nullable(),
  email: z.string().nullable(),
  github_username: z.string().nullable(),
  linkedin_url: z.string().nullable(),
  website_url: z.string().nullable(),
  role: z.enum(ROLES),
  is_active: z.boolean(),
  created_at: z.string(),
  has_identity: z.boolean(),
});

const peopleWireSchema = z.object({
  people: z.array(personWireSchema),
  deletion_sync: z
    .object({
      checked_at: z.string().nullable(),
      interval_seconds: z.number().int().positive(),
      stale: z.boolean(),
    })
    .nullable(),
});

export interface Person {
  readonly userId: string;
  readonly displayName: string | null;
  readonly email: string | null;
  /** A GitHub username, never a link. */
  readonly githubUsername: string | null;
  readonly linkedinUrl: string | null;
  readonly websiteUrl: string | null;
  readonly role: Role;
  readonly isActive: boolean;
  readonly createdAt: string;
  /** False when no provider identity maps to the account, so WorkOS holds no email for it. */
  readonly hasIdentity: boolean;
}

export interface DeletionSync {
  readonly checkedAt: string | null;
  readonly intervalSeconds: number;
  readonly stale: boolean;
}

export interface People {
  readonly people: readonly Person[];
  /** Null when no WorkOS application is configured. */
  readonly deletionSync: DeletionSync | null;
}

const errorWireSchema = z.object({ detail: z.unknown() });

export class PeopleRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "PeopleRequestError";
  }
}

async function peopleJson(path: string, init?: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/admin/people${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    redirectOnReauthRequired(result.status, payload);
    const parsed = errorWireSchema.safeParse(payload);
    const detail = parsed.success ? parsed.data.detail : null;
    throw new PeopleRequestError(
      detailMessage(payload) ??
        (typeof detail === "string" ? detail : `People request failed with HTTP ${result.status}`),
      result.status,
    );
  }
  return payload;
}

/** One `PersonRead` row from the API as the People page reads it. */
function person(wire: z.infer<typeof personWireSchema>): Person {
  return {
    userId: wire.user_id,
    displayName: wire.display_name,
    email: wire.email,
    githubUsername: wire.github_username,
    linkedinUrl: wire.linkedin_url,
    websiteUrl: wire.website_url,
    role: wire.role,
    isActive: wire.is_active,
    createdAt: wire.created_at,
    hasIdentity: wire.has_identity,
  };
}

export async function fetchPeople(signal?: AbortSignal): Promise<People> {
  const wire = peopleWireSchema.parse(await peopleJson("", { signal }));
  const sync = wire.deletion_sync;
  return {
    people: wire.people.map(person),
    deletionSync: sync && {
      checkedAt: sync.checked_at,
      intervalSeconds: sync.interval_seconds,
      stale: sync.stale,
    },
  };
}

export async function setPersonRole(userId: string, role: "contributor" | "dev"): Promise<Person> {
  const payload = await peopleJson(`/${encodeURIComponent(userId)}/role`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ role }),
  });
  return person(personWireSchema.parse(payload));
}

/** `InvitationRead`: a WorkOS invitation without its link, which stays with WorkOS. */
const invitationWireSchema = z.object({
  id: z.string(),
  email: z.string(),
  state: z.enum(["pending", "accepted", "expired", "revoked"]),
  expires_at: z.string(),
  created_at: z.string(),
});

export interface Invitation {
  readonly id: string;
  readonly email: string;
  readonly state: "pending" | "accepted" | "expired" | "revoked";
  readonly expiresAt: string;
  readonly createdAt: string;
}

function invitation(wire: z.infer<typeof invitationWireSchema>): Invitation {
  return {
    id: wire.id,
    email: wire.email,
    state: wire.state,
    expiresAt: wire.expires_at,
    createdAt: wire.created_at,
  };
}

export async function fetchInvitations(signal?: AbortSignal): Promise<Invitation[]> {
  const wire = z.array(invitationWireSchema).parse(await peopleJson("/invitations", { signal }));
  return wire.map(invitation);
}

export async function sendInvitation(email: string): Promise<Invitation> {
  const payload = await peopleJson("/invitations", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ email }),
  });
  return invitation(invitationWireSchema.parse(payload));
}

export async function changeInvitation(id: string, action: "resend" | "revoke"): Promise<Invitation> {
  const payload = await peopleJson(`/invitations/${encodeURIComponent(id)}/${action}`, { method: "POST" });
  return invitation(invitationWireSchema.parse(payload));
}
