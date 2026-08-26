import { SettingsSurface, type SettingsSection } from "./settings-surface";

export default async function SettingsPage({
  searchParams,
}: {
  searchParams: Promise<{ section?: string }>;
}) {
  const requested = (await searchParams).section;
  const section: SettingsSection =
    requested === "dataset-imports" ? "dataset-imports" : "credentials";
  return <SettingsSurface section={section} />;
}
