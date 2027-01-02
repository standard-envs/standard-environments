import type { Metadata } from "next";

import { openSignUpEnabled } from "@/lib/auth-config";

import { SETTINGS_SECTIONS, settingsSectionFrom } from "./settings-sections";
import { SettingsSurface } from "./settings-surface";

/** Emit the active Settings section label as the browser tab title. */
export async function generateMetadata({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}): Promise<Metadata> {
  const section = settingsSectionFrom((await searchParams).section);
  const label = SETTINGS_SECTIONS.find(/** Match the resolved Settings section metadata. */ (item) => item.id === section)?.label;
  return { title: label ?? "Settings" };
}

/** Render settings with the deployment's configured sign-up policy. */
export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const section = settingsSectionFrom((await searchParams).section);
  return <SettingsSurface section={section} openSignUp={openSignUpEnabled()} />;
}
