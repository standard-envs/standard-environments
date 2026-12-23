"use client";

import { useMarkContent } from "@/lib/page-reads";
import { useVault } from "@/data/hooks";
import { settingsLayout } from "@/data/layouts";
import { useDocs } from "@/lib/docs-context";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";

import { EXTRA_CREDENTIAL_PANELS, type CredentialPanelMeta } from "./credentials-extensions";
import { sectionVisibleTo } from "./settings-sections";

/** Validate that registered credential extension panels use unique ids. */
export function composeCredentialPanels(
  extra: readonly CredentialPanelMeta[],
): readonly CredentialPanelMeta[] {
  const seen = new Set<string>();
  for (const panel of extra) {
    if (seen.has(panel.id)) {
      throw new Error(`Duplicate credential panel id: ${panel.id}`);
    }
    seen.add(panel.id);
  }
  return extra;
}

const CREDENTIAL_PANELS = composeCredentialPanels(EXTRA_CREDENTIAL_PANELS);

/** Render the Settings Credentials section and any visible extension panels. */
export function CredentialsSettingsSection() {
  const { identity, capabilities } = useIdentity();
  const docs = useDocs();
  const extraPanels = CREDENTIAL_PANELS.filter(
    /** Keep only extension panels whose audience gate allows this viewer. */ (panel) =>
      sectionVisibleTo(panel.audience, capabilities),
  );
  const {
    resources,
    actions,
    isLoading,
    error,
    endpointsLoading,
    endpointsError,
    credentialUsageError,
  } = useVault(identity.userId, {
    credentialOptions: true,
    credentialUsage: true,
    agentRoster: true,
  });
  useMarkContent(!error && !isLoading && !endpointsLoading);

  return (
    <div className="mx-auto max-w-3xl p-4">
      <p data-docs-target="settings-credentials-runtime" tabIndex={-1} className="mb-4 text-[13px] leading-relaxed text-muted">
        Credentials you store here are delivered only through the provider path
        selected for a run and are never written into a bundle, image, or
        trajectory. Nothing you store is readable back through this page, the
        API, or an administrator view.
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
        <>
          {credentialUsageError ? (
            <p className="mb-3 rounded-[var(--radius)] border border-err bg-err-dim p-3 font-mono text-[12px] text-err">
              Saved usage answers failed to load ({credentialUsageError.message});
              Check usage reads them again.
            </p>
          ) : null}
          <div className="surface-card overflow-hidden">
            <ModuleHost
              layout={settingsLayout}
              slot="main"
              resources={resources}
              actions={{
                ...actions,
                "ui.openGuide": /** Select the guide and passage a module asked for in the Docs reader. */ (slug, blockId) =>
                  docs.select(slug, blockId),
              }}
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
        </>
      )}
      {extraPanels.map(
        /** Render each visible extension panel below the core content. */ (panel) => (
          <div key={panel.id} className="mt-4">
            {panel.render()}
          </div>
        ),
      )}
    </div>
  );
}
