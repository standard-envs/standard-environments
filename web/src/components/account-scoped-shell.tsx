"use client";

import type { ReactNode } from "react";
import { AppShell } from "@/components/app-shell";
import { LiveEventsProvider } from "@/lib/live-events";
import { useBenchmarkCacheStatus } from "@/lib/benchmark-cache/provider";
import { ZeroReadProvider } from "@/lib/zero-reads";

/** Mount identity-scoped reads and live updates around the application shell. */
export function AccountScopedShell({ children }: { children: ReactNode }) {
  const status = useBenchmarkCacheStatus();
  if (status === "identity-changed") return <AppShell>{null}</AppShell>;
  return <ZeroReadProvider><LiveEventsProvider><AppShell>{children}</AppShell></LiveEventsProvider></ZeroReadProvider>;
}
