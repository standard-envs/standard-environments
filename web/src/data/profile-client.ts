import { z } from "zod";

import { ROLES, type Role } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

/** The fields a user types, one row each: the form, the wire body and field errors read this. */
export const PROFILE_FIELDS = [
  { key: "firstName", wire: "first_name", label: "First name", placeholder: "" },
  { key: "lastName", wire: "last_name", label: "Last name", placeholder: "" },
  { key: "githubUsername", wire: "github_username", label: "GitHub", placeholder: "username" },
  {
    key: "linkedinUrl",
    wire: "linkedin_url",
    label: "LinkedIn",
    placeholder: "https://www.linkedin.com/in/…",
  },
  { key: "websiteUrl", wire: "website_url", label: "Website", placeholder: "https://…" },
] as const;

export type ProfileFieldKey = (typeof PROFILE_FIELDS)[number]["key"];
type ProfileWireKey = (typeof PROFILE_FIELDS)[number]["wire"];

/** What the form holds: every field as typed, blank for a cleared one. */
export type ProfileDraft = Readonly<Record<ProfileFieldKey, string>>;

/** `ProfileRead` as `routers/settings.py` returns it. */
const profileWireSchema = z.object({
  first_name: z.string().nullable(),
  last_name: z.string().nullable(),
  github_username: z.string().nullable(),
  linkedin_url: z.string().nullable(),
  website_url: z.string().nullable(),
  display_name: z.string().nullable(),
  email: z.string().nullable(),
  role: z.enum(ROLES),
});

export interface Profile extends Readonly<Record<ProfileFieldKey, string | null>> {
  /** The name other people see: first and last name, or a fixture account's label. */
  readonly displayName: string | null;
  /** The sign-in email from WorkOS; null in local fixture sign-in. */
  readonly email: string | null;
  readonly role: Role;
}

/**
 * The signed-in user's name for the shell and the Settings header: the saved one once the
 * profile is read (`known`), and until then the server-verified one, if there is any.
 */
export function ownName(
  profile: { readonly data?: Pick<Profile, "displayName">; readonly isSuccess: boolean },
  verifiedName: string,
): { readonly name: string | null; readonly known: boolean } {
  if (profile.isSuccess && profile.data) return { name: profile.data.displayName, known: true };
  return { name: verifiedName || null, known: false };
}

const errorWireSchema = z.object({ detail: z.unknown() });
const fieldErrorsWireSchema = z.array(
  z.object({ loc: z.array(z.union([z.string(), z.number()])), msg: z.string() }),
);

export class ProfileRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    /** The API's refusal for each field it named, keyed by form field. */
    readonly fieldErrors: Readonly<Partial<Record<ProfileFieldKey, string>>> = {},
  ) {
    super(message);
    this.name = "ProfileRequestError";
  }
}

function requestError(payload: unknown, status: number): ProfileRequestError {
  const parsed = errorWireSchema.safeParse(payload);
  const detail = parsed.success ? parsed.data.detail : null;
  const refusals = fieldErrorsWireSchema.safeParse(detail);
  const fieldErrors: Partial<Record<ProfileFieldKey, string>> = {};
  if (refusals.success) {
    for (const refusal of refusals.data) {
      const field = PROFILE_FIELDS.find((each) => each.wire === refusal.loc.at(-1));
      if (field) fieldErrors[field.key] = refusal.msg;
    }
  }
  return new ProfileRequestError(
    typeof detail === "string" ? detail : `Profile request failed with HTTP ${status}`,
    status,
    fieldErrors,
  );
}

async function profileJson(path: string, init: RequestInit): Promise<Profile> {
  const result = await fetch(`${API_BASE_URL}/settings/profile${path}`, init);
  const payload: unknown = await result.json().catch(() => null);
  if (!result.ok) throw requestError(payload, result.status);
  const wire = profileWireSchema.parse(payload);
  return {
    firstName: wire.first_name,
    lastName: wire.last_name,
    githubUsername: wire.github_username,
    linkedinUrl: wire.linkedin_url,
    websiteUrl: wire.website_url,
    displayName: wire.display_name,
    email: wire.email,
    role: wire.role,
  };
}

export function fetchProfile(signal?: AbortSignal): Promise<Profile> {
  return profileJson("", { signal });
}

export function writeProfile(draft: ProfileDraft): Promise<Profile> {
  const body: Partial<Record<ProfileWireKey, string>> = {};
  for (const field of PROFILE_FIELDS) body[field.wire] = draft[field.key];
  return profileJson("", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Asks the API to fill the email from WorkOS; a no-op when it is stored or unavailable. */
export function syncProfileEmail(): Promise<Profile> {
  return profileJson("/email-sync", { method: "POST" });
}
