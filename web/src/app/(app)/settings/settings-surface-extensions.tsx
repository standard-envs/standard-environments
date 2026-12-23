"use client";

import { ComputeUsage } from "./compute-usage";
import type { ExtraSettingsSection } from "./settings-extensions";
import type { SettingsSectionBodies } from "./settings-surface";

/** Render the panels registered in settings-extensions.ts. */
export const EXTRA_SECTION_BODY: SettingsSectionBodies<ExtraSettingsSection> = {
  "compute-usage": () => <ComputeUsage />,
};
