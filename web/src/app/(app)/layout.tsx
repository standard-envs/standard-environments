import { ZeroReadProvider } from "@/lib/zero-reads";
import { LiveEventsProvider } from "@/lib/live-events";
import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";

import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";
import { ProfileGate } from "./profile-gate";

import type { ReactNode } from "react";

import { AppShell } from "@/components/app-shell";

import { IdentityProvider } from "@/lib/identity";
import { workosEnabled } from "@/lib/auth-config";
import { authenticatedIdentity } from "@/lib/auth-session";

/** Keep one authenticated route tree; capabilities gate its pages (SPEC §6.2). */
export default async function AppLayout({ children }: { children: ReactNode }) {
  if (!workosEnabled()) return <BenchmarkCacheProvider shell><ZeroReadProvider><LiveEventsProvider><AppShell><ReadIntentPrefetch />{children}</AppShell></LiveEventsProvider></ZeroReadProvider></BenchmarkCacheProvider>;
  return <IdentityProvider initialIdentity={await authenticatedIdentity()}><ProfileGate><BenchmarkCacheProvider shell><ZeroReadProvider><LiveEventsProvider><AppShell><ReadIntentPrefetch />{children}</AppShell></LiveEventsProvider></ZeroReadProvider></BenchmarkCacheProvider></ProfileGate></IdentityProvider>;
}
