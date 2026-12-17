"use client";

import type { ExtraSettingsSection } from "./settings-extensions";
import type { SettingsSectionBodies } from "./settings-surface";

/** Client panel renderers for private settings sections; empty in public core. */
export const EXTRA_SECTION_BODY: SettingsSectionBodies<ExtraSettingsSection> = {};
