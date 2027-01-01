import type { ComponentType } from "react";

import type { SettingsAudience } from "@/app/(app)/settings/settings-sections";

/** Optional navigation link appended inside the bottom-left user profile popover. */
export interface UserMenuExtensionItem {
  readonly id: string;
  readonly label: string;
  readonly href: string;
  readonly audience?: SettingsAudience;
  readonly detail?: string;
}

/** Optional header components rendered at the top of the user profile popover (empty in public core). */
export const EXTRA_USER_MENU_HEADER_SLOTS: readonly ComponentType[] = [];

/** Optional navigation items rendered after Settings inside the user profile popover (empty in public core). */
export const EXTRA_USER_MENU_ITEMS: readonly UserMenuExtensionItem[] = [];
