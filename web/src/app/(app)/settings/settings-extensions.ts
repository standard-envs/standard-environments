import type { SettingsSectionMeta } from "./settings-sections";

/** Private settings sections composed into the hosted build; empty in public core. */
export const EXTRA_SETTINGS_SECTIONS = [] as const satisfies readonly SettingsSectionMeta[];

export type ExtraSettingsSection = (typeof EXTRA_SETTINGS_SECTIONS)[number]["id"];
