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

import { buttonVariants } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import { DOCS_TARGETS } from "@/lib/docs-targets";
import { roleLabel, useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { Activity } from "./activity";
import { ApiKeys } from "./api-keys";
import { ComputeUsage } from "./compute-usage";
import { Charges } from "./charges";
import { CredentialsSettingsSection } from "./credentials-settings-section";
import { DatasetImports } from "./dataset-imports";
import { FailedRuns } from "./failed-runs";
import { GatewayCallRecords } from "./gateway-call-records";
import { Plugins } from "./plugins";
import { People } from "./people";
import { Profile } from "./profile";
import { Organizations } from "./organizations";
import { TaskOrgs } from "./task-orgs";
import { Repositories } from "./repositories";
import {
  SETTINGS_SECTIONS,
  sectionVisibleTo,
  settingsSectionFrom,
  settingsSectionHref,
  type CoreSettingsSection,
  type SettingsSection,
  type SettingsSectionMeta,
} from "./settings-sections";
import { EXTRA_SECTION_BODY } from "./settings-surface-extensions";

export type { SettingsSection };

/** Render one settings section panel with the deployment's sign-up flag. */
export type SettingsSectionBody = (openSignUp: boolean) => React.ReactNode;

/** Map section ids to their client panel renderers. */
export type SettingsSectionBodies<Id extends string = string> = Record<Id, SettingsSectionBody>;

/** Core section panels, keyed by their id in `settings-sections.ts`. */
export const CORE_SECTION_BODY: SettingsSectionBodies<CoreSettingsSection> = {
  profile: () => <Profile />,
  credentials: () => <CredentialsSettingsSection />,
  "api-keys": () => (
    <>
      <ApiKeys />
      <GatewayCallRecords />
    </>
  ),
  repositories: () => <Repositories />,
  organizations: () => <Organizations />,
  charges: () => <Charges />,
  "task-orgs": () => <TaskOrgs />,
  "dataset-imports": () => <DatasetImports />,
  "failed-runs": () => <FailedRuns />,
  plugins: () => <Plugins />,
  people: (openSignUp) => <People openSignUp={openSignUp} />,
  "compute-usage": () => <ComputeUsage />,
  activity: () => <Activity />,
};

/** Extension renderer map whose keys cannot collide with `CoreSettingsSection`. */
export type ExtraSectionBodies<ExtraId extends string> = {
  readonly [K in ExtraId]: K extends CoreSettingsSection ? never : SettingsSectionBody;
};

/** Combine core and private settings panel renderers, throwing if an extension overrides a core key. */
export function composeSectionBodies<ExtraId extends string>(
  extra: ExtraSectionBodies<ExtraId>,
  core: SettingsSectionBodies<CoreSettingsSection> = CORE_SECTION_BODY,
): SettingsSectionBodies<CoreSettingsSection | ExtraId> {
  for (const id of Object.keys(extra)) {
    if (Object.hasOwn(core, id)) {
      throw new Error(`Duplicate settings section body: ${id}`);
    }
  }
  return { ...extra, ...core } as SettingsSectionBodies<CoreSettingsSection | ExtraId>;
}

/** Verify exact 1:1 parity between composed section metadata and section panel renderers. */
function verifySectionBodies(
  sections: readonly SettingsSectionMeta[],
  bodies: SettingsSectionBodies,
): void {
  const sectionIds = new Set<string>();
  for (const section of sections) {
    sectionIds.add(section.id);
    if (!Object.hasOwn(bodies, section.id)) {
      throw new Error(`Missing settings section body: ${section.id}`);
    }
  }
  for (const id of Object.keys(bodies)) {
    if (!sectionIds.has(id)) {
      throw new Error(`Unexpected settings section body: ${id}`);
    }
  }
}

/** Each section's body, keyed by its id in `settings-sections.ts` and verified at module load. */
const SECTION_BODY: SettingsSectionBodies<SettingsSection> = composeSectionBodies(EXTRA_SECTION_BODY);
verifySectionBodies(SETTINGS_SECTIONS, SECTION_BODY);

/** Map a settings section to its registered documentation target key. */
function settingsDocsTarget(section: string): string | undefined {
  const key = `settings-${section}`;
  return DOCS_TARGETS.some(/** Match a registered settings target key. */ (target) => target.key === key) ? key : undefined;
}

/** Render the Settings navigation strip and the selected section panel. */
export function SettingsSurface({
  section,
  openSignUp = false,
}: {
  section: string;
  openSignUp?: boolean;
}) {
  const { identity, capabilities } = useIdentity();
  const resolvedSection = settingsSectionFrom(section);
  const current = SETTINGS_SECTIONS.find(/** Match the active section metadata. */ (each) => each.id === resolvedSection);
  const allowed = current ? sectionVisibleTo(current.audience, capabilities) : false;
  const activeTarget = current ? settingsDocsTarget(current.id) : undefined;
  let panel: React.ReactNode = null;
  if (current) {
    if (allowed) {
      panel = SECTION_BODY[current.id]?.(openSignUp);
    } else {
      panel = (
        <p role="status" className="mx-auto max-w-3xl p-4 text-[13px] text-muted">
          {current.label}: not available for this identity.
        </p>
      );
    }
  }

  return (
    <div className="grid h-full grid-cols-1 grid-rows-[auto_auto_1fr] min-h-0 min-w-0 overflow-clip">
      <WorkspaceHeader
        sticky={false}
        title="Settings"
        description="Credentials, identity context, and dataset publication controls."
        actions={<Chip>{roleLabel(identity.role)}</Chip>}
      />

      <nav
        aria-label="Settings sections"
        className="flex gap-1 overflow-x-auto border-b border-border bg-panel/75 px-4 py-2 backdrop-blur"
      >
        {SETTINGS_SECTIONS.filter(/** Hide sections the viewer cannot access. */ (each) =>
          sectionVisibleTo(each.audience, capabilities),
        ).map((each) => (
          <Link
            key={each.id}
            href={settingsSectionHref(each.id)}
            data-docs-follow-target={settingsDocsTarget(each.id)}
            aria-current={current?.id === each.id ? "page" : undefined}
            className={cn(
              buttonVariants({
                variant: current?.id === each.id ? "default" : "ghost",
                size: "sm",
              }),
            )}
          >
            {each.label}
          </Link>
        ))}
      </nav>

      <div
        key={current?.id ?? resolvedSection}
        data-docs-target={activeTarget}
        tabIndex={activeTarget ? -1 : undefined}
        className="min-h-0 overflow-y-auto"
      >
        {panel}
      </div>
    </div>
  );
}
