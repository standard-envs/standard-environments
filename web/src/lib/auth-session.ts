import "server-only";

import { signOut, withAuth } from "@workos-inc/authkit-nextjs";
import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";

import type { Identity } from "@/contracts";
import { authConfiguration, safeReturnPath } from "@/lib/auth-config";

const principalSchema = z.object({
  user_id: z.string().min(1),
  role: z.enum(["contributor", "lab", "admin"]),
  capabilities: z.array(z.string()),
  display_name: z.string().nullable(),
});

function toSignIn(returnTo: string): never {
  redirect(`/auth/sign-in?returnTo=${encodeURIComponent(returnTo)}`);
}

export async function authenticatedIdentity(): Promise<Identity> {
  const returnTo = safeReturnPath((await headers()).get("x-ge-return-to"));
  const session = await withAuth();
  if (!session.user || !session.accessToken) toSignIn(returnTo);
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
