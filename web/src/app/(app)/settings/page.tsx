import { openSignUpEnabled } from "@/lib/auth-config";

import { settingsSectionFrom } from "./settings-sections";
import { SettingsSurface } from "./settings-surface";

/** Render settings with the deployment's configured sign-up policy. */
export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const section = settingsSectionFrom((await searchParams).section);
  return <SettingsSurface section={section} openSignUp={openSignUpEnabled()} />;
}
