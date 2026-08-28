"use client";

/**
 * User settings — credentials plus admin-only dataset publication controls.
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

import Link from "next/link";

import { buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { CredentialsSettingsSection } from "./credentials-settings-section";
import { DatasetImports } from "./dataset-imports";

export type SettingsSection = "credentials" | "dataset-imports";

export function SettingsSurface({ section }: { section: SettingsSection }) {
  const { identity, capabilities } = useIdentity();
  const canViewImports = capabilities.isAdmin;

  return (
    <div className="grid h-full grid-rows-[auto_auto_1fr] overflow-hidden">
      <WorkspaceHeader
        sticky={false}
        eyebrow="personal control plane"
        title="Settings"
        description="Credentials, identity context, and dataset publication controls."
        spec="SPEC §5.3c · §8.4j"
        actions={
          <>
            <Chip tone="accent">{identity.displayName}</Chip>
            <span className="hidden font-mono text-[10.5px] text-faint sm:inline">
              {identity.userId}
            </span>
          </>
        }
      />

      <nav
        aria-label="Settings sections"
        className="flex gap-1 border-b border-border bg-panel/75 px-4 py-2 backdrop-blur"
      >
        <Link
          href="/settings"
          aria-current={section === "credentials" ? "page" : undefined}
          className={cn(
            buttonVariants({
              variant: section === "credentials" ? "default" : "ghost",
              size: "sm",
            }),
          )}
        >
          Credentials
        </Link>
        {canViewImports ? (
          <Link
            href="/settings?section=dataset-imports"
            aria-current={section === "dataset-imports" ? "page" : undefined}
            className={cn(
              buttonVariants({
                variant:
                  section === "dataset-imports" ? "default" : "ghost",
                size: "sm",
              }),
            )}
          >
            Dataset imports
          </Link>
        ) : null}
      </nav>

      <div className="min-h-0 overflow-y-auto">
        {section === "dataset-imports" ? (
          canViewImports ? (
            <DatasetImports />
          ) : (
            <p role="status" className="mx-auto max-w-3xl p-4 text-[13px] text-muted">
              Dataset imports are not available for this identity.
            </p>
          )
        ) : (
          <CredentialsSettingsSection />
        )}
      </div>
    </div>
  );
}
