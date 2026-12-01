import "server-only";

import { withAuth, type UserInfo } from "@workos-inc/authkit-nextjs";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";

import { ROLES, type Identity } from "@/contracts";
import { authConfiguration, safeReturnPath, signInHref } from "@/lib/auth-config";
import { SITE_NAME } from "@/lib/site";

type WorkosSession = Pick<UserInfo, "user" | "accessToken">;

const principalSchema = z.object({
  user_id: z.string().min(1),
  role: z.enum(ROLES),
  capabilities: z.array(z.string()),
  display_name: z.string().nullable(),
});

/** The page the proxy says was requested, made safe to return to after sign-in. */
export async function requestedPath(): Promise<string> {
  return safeReturnPath((await headers()).get("x-ge-return-to"));
}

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
  const response = await fetch(`${authConfiguration().upstream}/identity/current`, {
    headers: { Authorization: `Bearer ${session.accessToken}` },
    cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10_000),
  });
  if (response.status === 401) return null;
  if (!response.ok) throw new Error(`Your ${SITE_NAME} account could not be verified. Please try again.`);
  const principal = principalSchema.parse(await response.json());
  return {
    userId: principal.user_id, role: principal.role,
    // GE preserves saved names and fills missing ones from its verified WorkOS lookup.
    displayName: principal.display_name ?? "",
    canReview: principal.capabilities.includes("can_review"),
    // The verified session's own email, so the profile page needs no REST read for it.
    email: session.user.email ?? null,
  };
}
