import type { ReactNode } from "react";

import { AppShell } from "@/components/app-shell";
import { redirect } from "next/navigation";

import { IdentityProvider, VISITOR } from "@/lib/identity";
import { isPublicPath, signInHref, workosEnabled } from "@/lib/auth-config";
import { optionalIdentity, requestedPath } from "@/lib/auth-session";

/**
 * One route group for the whole authenticated surface. There is deliberately
 * no `(contributor)` / `(lab)` / `(admin)` sibling — capability flags gate
 * rendering, and there is never a second copy of a page for a second role
 * (SPEC §6.2).
 */
export default async function AppLayout({ children }: { children: ReactNode }) {
  if (!workosEnabled()) return <AppShell>{children}</AppShell>;
  const identity = await optionalIdentity();
  if (identity === null) {
    // A visitor browses the benchmarks; any other page asks them to sign in.
    const requested = await requestedPath();
    if (!isPublicPath(requested)) redirect(signInHref(requested));
  }
  return <IdentityProvider initialIdentity={identity ?? VISITOR}><AppShell>{children}</AppShell></IdentityProvider>;
}
