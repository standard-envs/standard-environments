import "server-only";

import { withAuth, type UserInfo } from "@workos-inc/authkit-nextjs";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";

import { ROLES, type Identity } from "@/contracts";
import { authConfiguration, safeReturnPath, signInHref } from "@/lib/auth-config";
import { SITE_NAME } from "@/lib/site";

type WorkosSession = Pick<UserInfo, "user" | "accessToken">;

const VERIFICATION_ERROR = `Your ${SITE_NAME} account could not be verified. Please try again.`;

const principalSchema = z.object({
  user_id: z.string().min(1),
  role: z.enum(ROLES),
  capabilities: z.array(z.string()),
  display_name: z.string().nullable(),
});

/** GE could not answer the account check; this is not a rejected session. */
export class IdentityUnavailableError extends Error {
  /** Use the same safe account verification message for every transient failure. */
  constructor(cause?: unknown) {
    super(VERIFICATION_ERROR, { cause });
  }
}

/** The page the proxy says was requested, made safe to return to after sign-in. */
export async function requestedPath(): Promise<string> {
  return safeReturnPath((await headers()).get("x-ge-return-to"));
}

/** Require a WorkOS session and its verified GE principal. */
export async function authenticatedIdentity(): Promise<Identity> {
  const session = await withAuth();
  if (!session.user || !session.accessToken) redirect(signInHref(await requestedPath()));
  const identity = await verifiedIdentity(session);
  // 401: GE no longer trusts this WorkOS session. Only a route handler may clear its
  // cookies, and AuthKit re-issues it silently if we bounce to sign-in (ticket 403).
  if (identity === null) redirect("/auth/unverified");
  return identity;
}

/** GE's account for a WorkOS session, or null when GE answers 401; other failures throw. */
export async function verifiedIdentity(session: WorkosSession): Promise<Identity | null> {
  const url = `${authConfiguration().upstream}/identity/current`;
  const response = await fetch(url, {
    headers: { Authorization: `Bearer ${session.accessToken}` },
    cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10_000),
  }).catch(/** Distinguish unavailable transport from a rejected session. */ (cause: unknown) => {
    throw new IdentityUnavailableError(cause);
  });
  if (response.status === 401) return null;
  if (response.status >= 500) throw new IdentityUnavailableError();
  if (!response.ok) throw new Error(VERIFICATION_ERROR);
  const body = await response.text().catch(/** The deadline also applies to the response body. */ (cause: unknown) => {
    throw new IdentityUnavailableError(cause);
  });
  const principal = principalSchema.parse(JSON.parse(body));
  return {
    userId: principal.user_id, role: principal.role,
    // GE preserves saved names and fills missing ones from its verified WorkOS lookup.
    displayName: principal.display_name ?? "",
    canReview: principal.capabilities.includes("can_review"),
    // The verified session's own email, so the profile page needs no REST read for it.
    email: session.user.email ?? null,
  };
}
