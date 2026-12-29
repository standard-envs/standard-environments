import { z } from "zod";

import { ROLES, type Role } from "@/contracts";
import { API_BASE_URL } from "@/lib/api-base";

/** The fields a user types, one row each: the form, the wire body and field errors read this. */
export const PROFILE_FIELDS = [
  { key: "firstName", wire: "first_name", label: "First name", placeholder: "", required: true },
  { key: "lastName", wire: "last_name", label: "Last name", placeholder: "", required: true },
  { key: "githubUsername", wire: "github_username", label: "GitHub", placeholder: "username", required: false },
  {
    key: "linkedinUrl",
    wire: "linkedin_url",
    label: "LinkedIn",
    required: false,
    placeholder: "https://www.linkedin.com/in/…",
  },
  { key: "websiteUrl", wire: "website_url", label: "Website", placeholder: "https://…", required: false },
] as const;

export type ProfileFieldKey = (typeof PROFILE_FIELDS)[number]["key"];

const QUESTIONS = [
  { key: "building", wire: "building", label: "What are you building?", required: false },
  { key: "heardAbout", wire: "heard_about", label: "Where did you hear about us?", required: false },
] as const;

const NAMES = PROFILE_FIELDS.filter(/** The literal required flag narrows the type to the two names. */ (field) => field.required);
export const ONBOARDING_FIELDS = [...NAMES, ...QUESTIONS] as const;
type AnswerKey = (typeof QUESTIONS)[number]["key"];
type InputKey = ProfileFieldKey | AnswerKey;
export type OnboardingDraft = Readonly<Record<(typeof ONBOARDING_FIELDS)[number]["key"], string>>;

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
  profile_complete: z.boolean(),
  onboarding_pending: z.boolean().nullable(),
  building: z.string().nullable(),
  heard_about: z.string().nullable(),
});

export interface Profile extends Readonly<Record<InputKey, string | null>> {
  readonly onboardingPending: boolean | null;
  /** The name other people see: first and last name, or a fixture account's label. */
  readonly displayName: string | null;
  /** The sign-in email from WorkOS; null in local fixture sign-in. */
  readonly email: string | null;
  readonly role: Role;
  readonly profileComplete: boolean;
}

const errorWireSchema = z.object({ detail: z.unknown() });
const fieldErrorsWireSchema = z.array(
  z.object({ loc: z.array(z.union([z.string(), z.number()])), msg: z.string() }),
);

/** An account save or read refusal with any field errors the API supplied. */
export class ProfileRequestError extends Error {
  /** Retain the HTTP status and the fields that need correcting. */
  constructor(
    message: string,
    readonly status: number,
    /** The API's refusal for each field it named, keyed by form field. */
    readonly fieldErrors: Readonly<Partial<Record<InputKey, string>>> = {},
  ) {
    super(message);
    this.name = "ProfileRequestError";
  }
}

/** Map a validation refusal to the corresponding form control. */
function requestError(payload: unknown, status: number): ProfileRequestError {
  const parsed = errorWireSchema.safeParse(payload);
  const detail = parsed.success ? parsed.data.detail : null;
  const refusals = fieldErrorsWireSchema.safeParse(detail);
  const fieldErrors: Partial<Record<InputKey, string>> = {};
  if (refusals.success) {
    for (const refusal of refusals.data) {
      const field = [...PROFILE_FIELDS, ...QUESTIONS].find(/** Match the last path segment. */ (each) => each.wire === refusal.loc.at(-1));
      if (field) fieldErrors[field.key] = refusal.msg;
    }
  }
  return new ProfileRequestError(
    typeof detail === "string" ? detail : `Profile request failed with HTTP ${status}`,
    status,
    fieldErrors,
  );
}

/** Read the owner profile returned by either request. */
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
    profileComplete: wire.profile_complete,
    onboardingPending: wire.onboarding_pending,
    building: wire.building,
    heardAbout: wire.heard_about,
  };
}

/** Read the current account when its replica row is unavailable. */
export function fetchProfile(signal?: AbortSignal): Promise<Profile> {
  return profileJson("", { signal });
}

/** A nested response distinguishes an intentional skip from a later Settings edit. */
export function writeProfile(draft: ProfileDraft | OnboardingDraft): Promise<Profile> {
  const body = "building" in draft
    ? {
        ...Object.fromEntries(NAMES.map(/** Send only the names shown here. */ (field) => [field.wire, draft[field.key]])),
        onboarding: Object.fromEntries(QUESTIONS.map(/** Include blank answers. */ (field) => [field.wire, draft[field.key]])),
      }
    : Object.fromEntries(PROFILE_FIELDS.map(/** Replace the editable fields. */ (field) => [field.wire, draft[field.key]]));
  return profileJson("", {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}
