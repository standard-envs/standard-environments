"use client";

import type { ReactNode } from "react";

import type { SettingsAudience } from "./settings-sections";

/** Build-time extension panel rendered inside the Settings Credentials section. */
export interface CredentialPanelMeta {
  readonly id: string;
  readonly audience: SettingsAudience;
  readonly render: () => ReactNode;
}

/** Additional panels composed into the Credentials section at build time; empty by default. */
export const EXTRA_CREDENTIAL_PANELS: readonly CredentialPanelMeta[] = [];
