"use client";

import type { ReactNode } from "react";

import type { SettingsAudience } from "./settings-sections";

/** Build-time Credentials slot; render stays hook-free and outside the core page_load mark. */
export interface CredentialPanelMeta {
  readonly id: string;
  readonly audience: SettingsAudience;
  readonly render: () => ReactNode;
}

/** Additional panels composed into the Credentials section at build time; empty by default. */
export const EXTRA_CREDENTIAL_PANELS: readonly CredentialPanelMeta[] = [];
