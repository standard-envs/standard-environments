import "server-only";

import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";

import { ROLES, type Identity } from "@/contracts";
import { authConfiguration, safeReturnPath, signInHref } from "@/lib/auth-config";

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
  const identity = await optionalIdentity();
  if (identity === null) redirect(signInHref(await requestedPath()));
  return identity;
}

/** The verified account, or null for a visitor; never redirects to sign-in. */
export async function optionalIdentity(): Promise<Identity | null> {
  const session = await withAuth();
  if (!session.user || !session.accessToken) return null;
  const response = await fetch(`${authConfiguration().upstream}/identity/current`, {
    headers: { Authorization: `Bearer ${session.accessToken}` },
    cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10_000),
  });
  // 401: WorkOS still trusts a session GE no longer does (PR 241 reconciliation). End
  // that session first, or AuthKit re-issues it silently and sign-in loops (ticket 403).
  if (response.status === 401) await signOut({ returnTo: `${authConfiguration().origin}/auth/signed-out?reason=unverified` });
  if (!response.ok) throw new Error("Your GE account could not be verified. Please try again.");
  const principal = principalSchema.parse(await response.json());
  return {
    userId: principal.user_id, role: principal.role,
    displayName: principal.display_name ?? ([session.user.firstName, session.user.lastName].filter(Boolean).join(" ") || session.user.email || "Your account"),
    canReview: principal.capabilities.includes("can_review"),
  };
}
