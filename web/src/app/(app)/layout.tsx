import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";

import type { ReactNode } from "react";

import { AccountScopedShell } from "@/components/account-scoped-shell";
import { AccountRecoveryShell } from "@/components/app-shell";

import { IdentityProvider } from "@/lib/identity";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { workosEnabled } from "@/lib/auth-config";
import { authenticatedIdentity, IdentityUnavailableError } from "@/lib/auth-session";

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
  const identity = await authenticatedIdentity().catch(/** Keep redirects and unexpected failures distinct from an outage. */ (error: unknown) => {
    if (error instanceof IdentityUnavailableError) return null;
    throw error;
  });
  if (!identity) return <AccountRecoveryShell notice="Account verification is temporarily unavailable. Reload to try again." />;
  return (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        <AccountScopedShell profileGate>
          <ReadIntentPrefetch />
          {children}
        </AccountScopedShell>
      </ViewerQueryClient>
    </IdentityProvider>
  );
}
