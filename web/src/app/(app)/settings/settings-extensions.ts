import type { SettingsSectionMeta } from "./settings-sections";

/** Optional panels in their display order relative to the core tabs. */
export const EXTRA_SETTINGS_SECTIONS = [
  { id: "organizations", label: "Organizations", audience: "all", before: "task-orgs" },
  { id: "charges", label: "Charges", audience: "all", before: "task-orgs" },
  { id: "people", label: "People", audience: "owner", before: "activity" },
  { id: "compute-usage", label: "Compute usage", audience: "owner", before: "activity" },
] as const satisfies readonly SettingsSectionMeta[];

export type ExtraSettingsSection = (typeof EXTRA_SETTINGS_SECTIONS)[number]["id"];
