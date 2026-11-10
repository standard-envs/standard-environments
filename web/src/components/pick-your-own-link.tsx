import Link from "next/link";

import { pluginSettingsHref } from "@/app/(app)/settings/settings-sections";

/** Where a person with no pick of their own for a plugin goes to choose one: *plugin*'s
 *  own settings page when the caller knows it, else the Plugins tiles. */
export function PickYourOwnLink({ label, plugin }: { label: string; plugin?: string }) {
  return (
    <Link href={pluginSettingsHref(plugin)} title="Choose your own CLI, model and credential" className="font-mono text-[11px] text-accent underline">
      Set up {label}
    </Link>
  );
}
