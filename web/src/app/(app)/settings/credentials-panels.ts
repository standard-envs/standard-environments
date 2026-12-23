import type { ComponentType } from "react";

import { EXTRA_CREDENTIAL_PANELS } from "./credentials-extensions";
import type { SettingsAudience } from "./settings-sections";

/** Build-time Credentials slot; Body renders as a component outside the core page_load mark. */
export interface CredentialPanelMeta {
  readonly id: string;
  readonly audience: SettingsAudience;
  readonly Body: ComponentType;
}

/** Validate that registered credential extension panels use unique ids. */
export function composeCredentialPanels(
  extra: readonly CredentialPanelMeta[],
): readonly CredentialPanelMeta[] {
  const seen = new Set<string>();
  for (const panel of extra) {
    if (seen.has(panel.id)) {
      throw new Error(`Duplicate credential panel id: ${panel.id}`);
    }
    seen.add(panel.id);
  }
  return extra;
}

/** Composed Credentials extension panels, validated at module load. */
export const CREDENTIAL_PANELS = composeCredentialPanels(EXTRA_CREDENTIAL_PANELS);
