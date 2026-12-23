import type { SettingsSectionMeta } from "./settings-sections";

/** Optional panels in their display order relative to the core tabs. */
export const EXTRA_SETTINGS_SECTIONS = [] as const satisfies readonly SettingsSectionMeta[];

export type ExtraSettingsSection = (typeof EXTRA_SETTINGS_SECTIONS)[number]["id"];
