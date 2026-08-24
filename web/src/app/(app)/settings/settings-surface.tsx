"use client";

/**
 * User settings — the credential vault's surface (SPEC §8.4j, ticket 101).
 *
 * Thin, like every other host in this app: it fetches, it decides what the
 * viewer may do, and it hands a layout config to `ModuleHost`. Nothing inside
 * the panel is rendered by this file, which is what lets a second settings
 * section arrive as an entry in `settingsLayout` rather than as a rewrite.
 *
 * The identity line in the header is not decoration. Pre-auth there is one
 * principal and a role switcher (D2), and a credential is scoped to whoever
 * the server thinks you are — so "whose vault am I looking at?" has to be on
 * screen, or the first confusing bug report is someone who added a key as one
 * fixture user and looked for it as another.
 */

import { Chip } from "@/components/ui/chip";
import { useVault } from "@/data/hooks";
import { settingsLayout } from "@/data/layouts";
import { useIdentity } from "@/lib/identity";
import { ModuleHost } from "@/modules/host";

export function SettingsSurface() {
  const { identity, capabilities } = useIdentity();
  const { resources, actions, isLoading, error } = useVault(identity.userId);

  return (
    <div className="grid h-full grid-rows-[auto_1fr] overflow-hidden">
      <header className="flex h-[37px] shrink-0 items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <span className="section-label">Settings</span>
        <Chip>SPEC §5.3c · §8.4j</Chip>
        <div className="flex-1" />
        <Chip tone="accent">{identity.displayName}</Chip>
        <span className="font-mono text-[10.5px] text-faint">{identity.userId}</span>
      </header>

      <div className="min-h-0 overflow-y-auto">
        <div className="mx-auto max-w-3xl p-4">
          <p className="mb-4 text-[13px] leading-relaxed text-muted">
            Credentials you store here are injected into your runs as
            environment variables and are never written into a bundle, an
            image, or a trajectory. Nothing you store is readable back — not
            through this page, not through the API, and not by an
            administrator.
          </p>

          {error ? (
            <p className="rounded-[var(--radius)] border border-err bg-err-dim p-3 font-mono text-[12px] text-err">
              Failed to load credentials: {error.message}
            </p>
          ) : isLoading ? (
            <p className="p-3 font-mono text-[11.5px] text-faint">
              loading credentials…
            </p>
          ) : (
            <div className="overflow-hidden rounded-[var(--radius-lg)] border border-border bg-panel">
              <ModuleHost
                layout={settingsLayout}
                slot="main"
                resources={resources}
                actions={actions}
                capabilities={capabilities}
              />
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
