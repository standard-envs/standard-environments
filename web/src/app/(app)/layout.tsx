import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";

import type { ReactNode } from "react";

import { AccountScopedShell } from "@/components/account-scoped-shell";

import { IdentityProvider } from "@/lib/identity";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { workosEnabled } from "@/lib/auth-config";
import { authenticatedIdentity } from "@/lib/auth-session";

/** Keep one authenticated route tree; capabilities gate its pages (SPEC §6.2). */
export default async function AppLayout({ children }: { children: ReactNode }) {
  if (!workosEnabled()) {
    return (
      <ViewerQueryClient>
        <AccountScopedShell>
          <ReadIntentPrefetch />
          {children}
        </AccountScopedShell>
      </ViewerQueryClient>
    );
  }
  return (
    <IdentityProvider initialIdentity={await authenticatedIdentity()}>
      <ViewerQueryClient>
        <AccountScopedShell profileGate>
          <ReadIntentPrefetch />
          {children}
        </AccountScopedShell>
      </ViewerQueryClient>
    </IdentityProvider>
  );
}
