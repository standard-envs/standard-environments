import { EXTRA_SETTINGS_SECTIONS } from "./settings-extensions";

/** Who sees a section: everyone, anyone who can write, the owner and devs, or the owner alone. */
export type SettingsAudience = "all" | "write" | "admin" | "owner";

/** Sidebar heading group for one Settings section; extensions default by audience when omitted. */
export type SettingsGroup = "account" | "workspace" | "administration";

/** Server-safe metadata describing one Settings navigation tab and its audience gate. */
export interface SettingsSectionMeta {
  readonly id: string;
  readonly label: string;
  readonly audience: SettingsAudience;
  readonly group?: SettingsGroup;
  readonly before?: CoreSettingsSection;
}

/** Public core settings sections, one row each. Server-safe: `page.tsx` reads it too. */
export const CORE_SETTINGS_SECTIONS = [
  { id: "profile", label: "Profile", audience: "all", group: "account" },
  { id: "credentials", label: "Credentials", audience: "all", group: "account" },
  { id: "api-keys", label: "API keys", audience: "all", group: "account" },
  { id: "repositories", label: "Repositories", audience: "all", group: "workspace" },
  { id: "databases", label: "Databases", audience: "all", group: "workspace" },
  { id: "task-orgs", label: "Task orgs", audience: "write", group: "workspace" },
  { id: "dataset-imports", label: "Dataset imports", audience: "admin", group: "administration" },
  { id: "failed-runs", label: "Failed runs", audience: "admin", group: "administration" },
  { id: "plugins", label: "Plugins", audience: "all", group: "workspace" },
  { id: "activity", label: "Activity", audience: "owner", group: "administration" },
] as const satisfies readonly SettingsSectionMeta[];

export type CoreSettingsSection = (typeof CORE_SETTINGS_SECTIONS)[number]["id"];

/** Insert extensions before their named core tab or append them in registration order. */
export function composeSettingsSections<const Extra extends readonly SettingsSectionMeta[]>(
  extra: Extra,
): readonly ((typeof CORE_SETTINGS_SECTIONS)[number] | Extra[number])[] {
  const sections: ((typeof CORE_SETTINGS_SECTIONS)[number] | Extra[number])[] = [...CORE_SETTINGS_SECTIONS];
  for (const section of extra) {
    if (sections.some(/** Check both core and earlier extensions. */ (tab) => tab.id === section.id)) {
      throw new Error(`Duplicate settings section id: ${section.id}`);
    }
    const index = sections.findIndex(/** Locate the core tab after this extension. */ (tab) => tab.id === section.before);
    if (index < 0) sections.push(section);
    else sections.splice(index, 0, section);
  }
  return sections;
}

/** The active build's settings sections, composed from core and build-time extensions. */
export const SETTINGS_SECTIONS = composeSettingsSections(EXTRA_SETTINGS_SECTIONS);

export type SettingsSection = (typeof SETTINGS_SECTIONS)[number]["id"];

export const DEFAULT_SETTINGS_SECTION: CoreSettingsSection = "credentials";

/** Retired section ids that open a current section, one row each; drop a row when a live section takes its id. */
const SECTION_ALIASES = new Map<string | undefined, SettingsSection>();

/** The section a URL's `section` names, falling back to default or the first supplied section. */
export function settingsSectionFrom<
  const Sections extends readonly SettingsSectionMeta[] = typeof SETTINGS_SECTIONS,
>(
  requested: string | undefined,
  sections: Sections = SETTINGS_SECTIONS as unknown as Sections,
): Sections[number]["id"] | typeof DEFAULT_SETTINGS_SECTION {
  const id = SECTION_ALIASES.get(requested) ?? requested;
  return (
    sections.find(/** Match a registered section id. */ (section) => section.id === id)?.id ??
    sections.find(/** Prefer the default section when present in sections. */ (section) => section.id === DEFAULT_SETTINGS_SECTION)?.id ??
    sections[0]?.id ??
    DEFAULT_SETTINGS_SECTION
  );
}

/** Build the Settings route URL for a section id, omitting the default query parameter. */
export function settingsSectionHref(section: string): string {
  return section === DEFAULT_SETTINGS_SECTION
    ? "/settings"
    : `/settings?section=${encodeURIComponent(section)}`;
}

/** The Plugins section, or one plugin's own settings page when *plugin* names it. */
export function pluginSettingsHref(plugin?: string): string {
  const section = settingsSectionHref("plugins");
  return plugin ? `${section}&plugin=${encodeURIComponent(plugin)}` : section;
}

/** Check whether a viewer's capabilities satisfy a settings section's audience gate. */
export function sectionVisibleTo(
  audience: SettingsAudience,
  capabilities: { readonly isAdmin: boolean; readonly isOwner: boolean; readonly canWrite: boolean },
): boolean {
  if (audience === "owner") return capabilities.isOwner;
  if (audience === "write") return capabilities.canWrite;
  return audience === "all" || capabilities.isAdmin;
}
