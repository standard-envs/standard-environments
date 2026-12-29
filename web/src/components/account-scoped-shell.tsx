"use client";

import type { ReactNode } from "react";
import { AppShell } from "@/components/app-shell";
import { AppAnalytics } from "@/components/app-analytics";
import { ProfileGate } from "@/components/profile-gate";
import { AccessReset } from "@/data/access-reset";
import { LiveEventsProvider } from "@/lib/live-events";
import { BenchmarkSession, useBenchmarkSessionStatus } from "@/lib/benchmark-session";
import { ZeroReadProvider } from "@/lib/zero-reads";

/** Mount identity-scoped reads and live updates around the application shell; *profileGate*
 * adds the "add your name" banner inside the replica provider, so its read reaches Zero. */
export function AccountScopedShell({ children, profileGate = false }: { children: ReactNode; profileGate?: boolean }) {
  return <BenchmarkSession><ScopedContent profileGate={profileGate}>{children}</ScopedContent></BenchmarkSession>;
}

/** Tear down private transports when a different account is active. */
function ScopedContent({ children, profileGate }: { children: ReactNode; profileGate: boolean }) {
  const status = useBenchmarkSessionStatus();
  if (status === "identity-changed") return <AppShell>{null}</AppShell>;
  const shell = <LiveEventsProvider><AppShell>{children}</AppShell></LiveEventsProvider>;
  return (
    <ZeroReadProvider>
      <AccessReset />
      {profileGate ? <ProfileGate><AppAnalytics />{shell}</ProfileGate> : shell}
    </ZeroReadProvider>
  );
}
