"use client";

import { useVault } from "@/data/hooks";
import { settingsLayout } from "@/data/layouts";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";

export function CredentialsSettingsSection() {
  const { identity, capabilities } = useIdentity();
  const {
    resources,
    actions,
    isLoading,
    error,
    endpointsLoading,
    endpointsError,
  } = useVault(identity.userId);

  return (
    <div className="mx-auto max-w-3xl p-4">
      <p className="mb-4 text-[13px] leading-relaxed text-muted">
        Credentials you store here are injected into your runs as environment
        variables and are never written into a bundle, an image, or a
        trajectory. Nothing you store is readable back — not through this page,
        not through the API, and not by an administrator.
      </p>

      {error ? (
        <p className="rounded-[var(--radius)] border border-err bg-err-dim p-3 font-mono text-[12px] text-err">
          Failed to load credentials: {error.message}
        </p>
      ) : isLoading || endpointsLoading ? (
        <p className="p-3 font-mono text-[11.5px] text-faint">
          loading credentials…
        </p>
      ) : (
        <div className="surface-card overflow-hidden">
          <ModuleHost
            layout={settingsLayout}
            slot="main"
            resources={resources}
            actions={actions}
            capabilities={capabilities}
            missingResourceFallback={(missing) =>
              missing.includes("endpoints") && endpointsError ? (
                <p className="m-3 rounded-[var(--radius)] border border-err bg-err-dim p-3 font-mono text-[12px] text-err">
                  Failed to load self-hosted servers: {endpointsError.message}
                </p>
              ) : undefined
            }
          />
        </div>
      )}
    </div>
  );
}
