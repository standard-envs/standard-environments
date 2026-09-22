/** The settings sections, one row each. Server-safe: `page.tsx` reads it too. */
export const SETTINGS_SECTIONS = [
  { id: "credentials", label: "Credentials", adminOnly: false },
  { id: "spend-limit", label: "Spend limit", adminOnly: false },
  { id: "dataset-imports", label: "Dataset imports", adminOnly: true },
  { id: "failed-runs", label: "Failed runs", adminOnly: true },
] as const;

export type SettingsSection = (typeof SETTINGS_SECTIONS)[number]["id"];

export const DEFAULT_SETTINGS_SECTION: SettingsSection = "credentials";

export function settingsSectionFrom(requested: string | undefined): SettingsSection {
  return (
    SETTINGS_SECTIONS.find((section) => section.id === requested)?.id ??
    DEFAULT_SETTINGS_SECTION
  );
}

export function settingsSectionHref(section: SettingsSection): string {
  return section === DEFAULT_SETTINGS_SECTION
    ? "/settings"
    : `/settings?section=${section}`;
}
