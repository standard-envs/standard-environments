import { authConfiguration } from "@/lib/auth-config";

import { settingsSectionFrom } from "./settings-sections";
import { SettingsSurface } from "./settings-surface";

/** Render settings with the sign-up policy for the configured app origin. */
export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const section = settingsSectionFrom((await searchParams).section);
  return <SettingsSurface section={section} openSignUp={authConfiguration().origin === "https://app.standardenvs.com"} />;
}
