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
 * fixture user and looked for it as another. It shows the role label only: the
 * signed-in person's name is set under Profile, and the account id is never printed.
 */

import Link from "next/link";

import { SkillActivations } from "@/components/task-qa/skill-activations";
import { buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { roleLabel, useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { Activity } from "./activity";
import { ApiKeys } from "./api-keys";
import { ComputeUsage } from "./compute-usage";
import { CredentialsSettingsSection } from "./credentials-settings-section";
import { DatasetImports } from "./dataset-imports";
import { FailedRuns } from "./failed-runs";
import { Plugins } from "./plugins";
import { People } from "./people";
import { Profile } from "./profile";
import { Organizations } from "./organizations";
import { Repositories } from "./repositories";
import { SpendLimit } from "./spend-limit";
import {
  SETTINGS_SECTIONS,
  sectionVisibleTo,
  settingsSectionHref,
  type SettingsSection,
} from "./settings-sections";

export type { SettingsSection };

/** Each section's body, keyed by its id in `settings-sections.ts`. */
const SECTION_BODY: Record<SettingsSection, () => React.ReactNode> = {
  profile: () => <Profile />,
  credentials: () => <CredentialsSettingsSection />,
  "spend-limit": () => <SpendLimit />,
  "api-keys": () => <ApiKeys />,
  repositories: () => <Repositories />,
  organizations: () => <Organizations />,
  "dataset-imports": () => <DatasetImports />,
  "failed-runs": () => <FailedRuns />,
  plugins: () => <Plugins />,
  "skill-revisions": () => <SkillActivations />,
  people: () => <People />,
  "compute-usage": () => <ComputeUsage />,
  activity: () => <Activity />,
};

/** Map a settings section to its registered documentation target key. */
function settingsDocsTarget(section: SettingsSection): string | undefined {
  if (
    section === "profile" ||
    section === "credentials" ||
    section === "spend-limit" ||
    section === "api-keys" ||
    section === "repositories" ||
    section === "organizations" ||
    section === "skill-revisions"
  ) {
    return `settings-${section}`;
  }
  return undefined;
}

export function SettingsSurface({ section }: { section: SettingsSection }) {
  const { identity, capabilities } = useIdentity();
  const current = SETTINGS_SECTIONS.find((each) => each.id === section)!;
  const allowed = sectionVisibleTo(current.audience, capabilities);
  const activeTarget = settingsDocsTarget(section);

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_auto_1fr] overflow-hidden">
      <WorkspaceHeader
        sticky={false}
        eyebrow="personal control plane"
        title="Settings"
        description="Credentials, identity context, and dataset publication controls."
        actions={<Chip>{roleLabel(identity.role)}</Chip>}
      />

      <nav
        aria-label="Settings sections"
        className="flex gap-1 overflow-x-auto border-b border-border bg-panel/75 px-4 py-2 backdrop-blur"
      >
        {SETTINGS_SECTIONS.filter((each) =>
          sectionVisibleTo(each.audience, capabilities),
        ).map((each) => (
          <Link
            key={each.id}
            href={settingsSectionHref(each.id)}
            data-docs-follow-target={settingsDocsTarget(each.id)}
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

      <div
        key={section}
        data-docs-target={activeTarget}
        tabIndex={activeTarget ? -1 : undefined}
        className="min-h-0 overflow-y-auto"
      >
        {allowed ? (
          SECTION_BODY[section]()
        ) : (
          <p role="status" className="mx-auto max-w-3xl p-4 text-[13px] text-muted">
            {current.label}: not available for this identity.
          </p>
        )}
      </div>
    </div>
  );
}
