import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

/** `OrgMemberRead` as `routers/orgs.py` returns it. */
const memberWireSchema = z.object({
  user_id: z.string(),
  display_name: z.string().nullable(),
  email: z.string().nullable(),
  role: z.enum(["owner", "member"]),
  via_github: z.boolean(),
});

const orgWireSchema = z.object({
  name: z.string(),
  display_name: z.string().nullable(),
  github_login: z.string().nullable(),
  role: z.enum(["owner", "member"]),
  members: z.array(memberWireSchema),
});

export interface OrgMember {
  readonly userId: string;
  readonly displayName: string | null;
  readonly email: string | null;
  readonly role: "owner" | "member";
  /** A member through the org's linked GitHub Organization, not a named row. */
  readonly viaGithub: boolean;
}

export interface Org {
  /** The `org` of `org/name` that members publish tasks under. */
  readonly name: string;
  readonly displayName: string | null;
  readonly githubLogin: string | null;
  /** The signed-in user's role in this org. */
  readonly role: "owner" | "member";
  readonly members: readonly OrgMember[];
}

export interface Orgs {
  readonly orgs: readonly Org[];
  /** GitHub Organizations the user's connected installations name, which an org may link. */
  readonly githubOrganizations: readonly string[];
}

/** A refused org request, carrying the API's `detail` message. */
export class OrgRequestError extends Error {
  /** Keeps the status beside the message. */
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "OrgRequestError";
  }
}

/** The API's snake_case org, as the page's camelCase `Org`. */
function fromWire(wire: z.infer<typeof orgWireSchema>): Org {
  return {
    name: wire.name,
    displayName: wire.display_name,
    githubLogin: wire.github_login,
    role: wire.role,
    members: wire.members.map((member) => ({
      userId: member.user_id,
      displayName: member.display_name,
      email: member.email,
      role: member.role,
      viaGithub: member.via_github,
    })),
  };
}

/** One call under `/orgs`; a refusal throws `OrgRequestError` with the API's detail. */
async function orgsRequest(path: string, init: RequestInit): Promise<unknown> {
  const result = await fetch(`${API_BASE_URL}/orgs${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) {
    const detail = z.object({ detail: z.unknown() }).safeParse(payload);
    const message = detail.success && typeof detail.data.detail === "string"
      ? detail.data.detail
      : `Organization request failed with HTTP ${result.status}`;
    throw new OrgRequestError(message, result.status);
  }
  return payload;
}

/** A JSON request body for `orgsRequest`. */
function json(method: string, body: unknown): RequestInit {
  return { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) };
}

/** The user's orgs, and the GitHub Organizations they could link one to. */
export async function fetchOrgs(signal?: AbortSignal): Promise<Orgs> {
  const wire = z
    .object({ orgs: z.array(orgWireSchema), github_organizations: z.array(z.string()) })
    .parse(await orgsRequest("", { signal }));
  return { orgs: wire.orgs.map(fromWire), githubOrganizations: wire.github_organizations };
}

/** Claims an unused org name; the caller becomes its owner. */
export async function createOrg(name: string, displayName: string | null): Promise<Org> {
  return fromWire(orgWireSchema.parse(await orgsRequest("", json("POST", { name, display_name: displayName }))));
}

/** Adds a member by the email they signed in with. */
export async function addOrgMember(org: string, email: string): Promise<Org> {
  const path = `/${encodeURIComponent(org)}/members`;
  return fromWire(orgWireSchema.parse(await orgsRequest(path, json("POST", { email }))));
}

/** Removes a named member. */
export async function removeOrgMember(org: string, userId: string): Promise<Org> {
  const path = `/${encodeURIComponent(org)}/members/${encodeURIComponent(userId)}`;
  return fromWire(orgWireSchema.parse(await orgsRequest(path, { method: "DELETE" })));
}

/** Deletes an org and its member list; tasks published under its name stay. */
export async function deleteOrg(org: string): Promise<void> {
  await orgsRequest(`/${encodeURIComponent(org)}`, { method: "DELETE" });
}

/** Links the org to a GitHub Organization, or unlinks it with null. */
export async function linkOrgGithub(org: string, githubLogin: string | null): Promise<Org> {
  const path = `/${encodeURIComponent(org)}/github`;
  return fromWire(orgWireSchema.parse(await orgsRequest(path, json("PUT", { github_login: githubLogin }))));
}
