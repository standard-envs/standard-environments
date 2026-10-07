"use client";

/**
 * User settings — credentials plus the admin-only sections in `settings-sections.ts`.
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
 * fixture user and looked for it as another. It reads as a name and a role
 * label; the account id is never printed.
 */

import Link from "next/link";

import { buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { UNNAMED } from "@/components/person-name";
import { WorkspaceHeader } from "@/components/workspace-header";
import { ownName } from "@/data/profile-client";
import { useProfile } from "@/data/profile-hooks";
import { roleLabel, useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { CredentialsSettingsSection } from "./credentials-settings-section";
import { DatasetImports } from "./dataset-imports";
import { FailedRuns } from "./failed-runs";
import { People } from "./people";
import { Profile } from "./profile";
import { SpendLimit } from "./spend-limit";
import {
  SETTINGS_SECTIONS,
  sectionVisibleTo,
  settingsSectionHref,
  type SettingsSection,
} from "./settings-sections";

export type { SettingsSection };

const SECTION_BODY: Record<SettingsSection, () => React.ReactNode> = {
  profile: () => <Profile />,
  credentials: () => <CredentialsSettingsSection />,
  "spend-limit": () => <SpendLimit />,
  "dataset-imports": () => <DatasetImports />,
  "failed-runs": () => <FailedRuns />,
  people: () => <People />,
};

export function SettingsSurface({ section }: { section: SettingsSection }) {
  const { identity, capabilities } = useIdentity();
  const own = ownName(useProfile(identity.userId), identity.displayName);
  const current = SETTINGS_SECTIONS.find((each) => each.id === section)!;
  const allowed = sectionVisibleTo(current.audience, capabilities);

  return (
    <div className="grid h-full grid-rows-[auto_auto_1fr] overflow-hidden">
      <WorkspaceHeader
        sticky={false}
        eyebrow="personal control plane"
        title="Settings"
        description="Credentials, identity context, and dataset publication controls."
        actions={
          <>
            {own.name || own.known ? (
              <Chip tone="accent">{own.name ?? UNNAMED}</Chip>
            ) : null}
            <Chip>{roleLabel(identity.role)}</Chip>
          </>
        }
      />

      <nav
        aria-label="Settings sections"
        className="flex gap-1 border-b border-border bg-panel/75 px-4 py-2 backdrop-blur"
      >
        {SETTINGS_SECTIONS.filter((each) =>
          sectionVisibleTo(each.audience, capabilities),
        ).map((each) => (
          <Link
            key={each.id}
            href={settingsSectionHref(each.id)}
            aria-current={section === each.id ? "page" : undefined}
            className={cn(
              buttonVariants({
                variant: section === each.id ? "default" : "ghost",
                size: "sm",
              }),
            )}
          >
            {each.label}
          </Link>
        ))}
      </nav>

      <div className="min-h-0 overflow-y-auto">
        {allowed ? (
          SECTION_BODY[section]()
        ) : (
          <p role="status" className="mx-auto max-w-3xl p-4 text-[13px] text-muted">
            {current.label} are not available for this identity.
          </p>
        )}
      </div>
    </div>
  );
}
