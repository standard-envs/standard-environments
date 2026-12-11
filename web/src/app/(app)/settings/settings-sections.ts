/** Who sees a section: everyone, anyone who can write, the owner and devs, or the owner alone. */
export type SettingsAudience = "all" | "write" | "admin" | "owner";

/** The settings sections, one row each. Server-safe: `page.tsx` reads it too. */
export const SETTINGS_SECTIONS = [
  { id: "profile", label: "Profile", audience: "all" },
  { id: "credentials", label: "Credentials", audience: "all" },
  { id: "api-keys", label: "API keys", audience: "all" },
  { id: "repositories", label: "Repositories", audience: "all" },
  { id: "organizations", label: "Organizations", audience: "all" },
  { id: "charges", label: "Charges", audience: "all" },
  { id: "task-orgs", label: "Task orgs", audience: "write" },
  { id: "dataset-imports", label: "Dataset imports", audience: "admin" },
  { id: "failed-runs", label: "Failed runs", audience: "admin" },
  { id: "plugins", label: "Plugins", audience: "all" },
  { id: "people", label: "People", audience: "owner" },
  { id: "compute-usage", label: "Compute usage", audience: "owner" },
  { id: "activity", label: "Activity", audience: "owner" },
] as const satisfies readonly { id: string; label: string; audience: SettingsAudience }[];

export type SettingsSection = (typeof SETTINGS_SECTIONS)[number]["id"];

export const DEFAULT_SETTINGS_SECTION: SettingsSection = "credentials";

/** Retired section ids that open a current section, one row each; drop a row when a live section takes its id. */
const SECTION_ALIASES = new Map<string | undefined, SettingsSection>();

/** The section a URL's `section` names, following a retired id to its current one. */
export function settingsSectionFrom(requested: string | undefined): SettingsSection {
  const id = SECTION_ALIASES.get(requested) ?? requested;
  return (
    SETTINGS_SECTIONS.find((section) => section.id === id)?.id ??
    DEFAULT_SETTINGS_SECTION
  );
}

export function settingsSectionHref(section: SettingsSection): string {
  return section === DEFAULT_SETTINGS_SECTION
    ? "/settings"
    : `/settings?section=${section}`;
}

/** The Plugins section, or one plugin's own settings page when *plugin* names it. */
export function pluginSettingsHref(plugin?: string): string {
  const section = settingsSectionHref("plugins");
  return plugin ? `${section}&plugin=${encodeURIComponent(plugin)}` : section;
}

export function sectionVisibleTo(
  audience: SettingsAudience,
  capabilities: { readonly isAdmin: boolean; readonly isOwner: boolean; readonly canWrite: boolean },
): boolean {
  if (audience === "owner") return capabilities.isOwner;
  if (audience === "write") return capabilities.canWrite;
  return audience === "all" || capabilities.isAdmin;
}
