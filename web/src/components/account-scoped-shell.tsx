"use client";

import type { ReactNode } from "react";
import { AppShell } from "@/components/app-shell";
import { ProfileGate } from "@/components/profile-gate";
import { LiveEventsProvider } from "@/lib/live-events";
import { useBenchmarkCacheStatus } from "@/lib/benchmark-cache/provider";
import { ZeroReadProvider } from "@/lib/zero-reads";

/** Mount identity-scoped reads and live updates around the application shell; *profileGate*
 * adds the "add your name" banner inside the replica provider, so its read reaches Zero. */
export function AccountScopedShell({ children, profileGate = false }: { children: ReactNode; profileGate?: boolean }) {
  const status = useBenchmarkCacheStatus();
  if (status === "identity-changed") return <AppShell>{null}</AppShell>;
  const shell = <LiveEventsProvider><AppShell>{children}</AppShell></LiveEventsProvider>;
  return <ZeroReadProvider>{profileGate ? <ProfileGate>{shell}</ProfileGate> : shell}</ZeroReadProvider>;
}
