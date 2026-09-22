import { settingsSectionFrom } from "./settings-sections";
import { SettingsSurface } from "./settings-surface";

export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const section = settingsSectionFrom((await searchParams).section);
  return <SettingsSurface section={section} />;
}
