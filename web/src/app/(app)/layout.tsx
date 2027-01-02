import { ReadIntentPrefetch } from "@/components/read-intent-prefetch";

import type { Metadata } from "next";
import type { ReactNode } from "react";

import { AccountScopedShell } from "@/components/account-scoped-shell";
import { AccountRecoveryShell } from "@/components/app-shell";

import { IdentityProvider } from "@/lib/identity";
import { ViewerQueryClient } from "@/lib/viewer-cache";
import { workosEnabled } from "@/lib/auth-config";
import { authenticatedIdentity, IdentityUnavailableError } from "@/lib/auth-session";
import { EARLY_MINT_SCRIPT, viewerScope } from "@/lib/early-mint";
import { SITE_NAME } from "@/lib/site";

export const metadata: Metadata = {
  title: { default: SITE_NAME, template: `%s — ${SITE_NAME}` },
  robots: { index: false, follow: false },
};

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
  // The verified document starts the replica's token mint as it parses, for the provider to take once (STA-463).
  // Review finding (a development viewer's provider never takes this mint), shown invalid: the script renders only under
  // IdentityProvider's verified identity, where useIdentity's isDevelopment is false; the dev branch above renders none.
  const earlyMint = !!process.env.NEXT_PUBLIC_GE_ZERO_URL;
  return (
    <IdentityProvider initialIdentity={identity}>
      <ViewerQueryClient>
        {earlyMint && <script data-scope={viewerScope(identity)} dangerouslySetInnerHTML={{ __html: EARLY_MINT_SCRIPT }} />}
        <AccountScopedShell profileGate>
          <ReadIntentPrefetch />
          {children}
        </AccountScopedShell>
      </ViewerQueryClient>
    </IdentityProvider>
  );
}
