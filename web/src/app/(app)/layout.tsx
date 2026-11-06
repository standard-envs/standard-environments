import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";

import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";
import { ProfileGate } from "./profile-gate";

import type { ReactNode } from "react";

import { AccountScopedShell } from "@/components/account-scoped-shell";

import { IdentityProvider } from "@/lib/identity";
import { workosEnabled } from "@/lib/auth-config";
import { authenticatedIdentity } from "@/lib/auth-session";

/** Keep one authenticated route tree; capabilities gate its pages (SPEC §6.2). */
export default async function AppLayout({ children }: { children: ReactNode }) {
  if (!workosEnabled()) return <BenchmarkCacheProvider shell><AccountScopedShell><ReadIntentPrefetch />{children}</AccountScopedShell></BenchmarkCacheProvider>;
  return <IdentityProvider initialIdentity={await authenticatedIdentity()}><ProfileGate><BenchmarkCacheProvider shell><AccountScopedShell><ReadIntentPrefetch />{children}</AccountScopedShell></BenchmarkCacheProvider></ProfileGate></IdentityProvider>;
}
