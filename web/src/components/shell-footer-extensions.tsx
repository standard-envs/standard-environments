import type { ComponentType } from "react";

import type { UserMenuExtensionItem } from "@/components/user-profile-menu";

/** Optional header components rendered at the top of the user profile popover (empty in public core). */
export const EXTRA_USER_MENU_HEADER_SLOTS: readonly ComponentType[] = [];

/** Optional navigation items rendered after Settings inside the user profile popover (empty in public core). */
export const EXTRA_USER_MENU_ITEMS: readonly UserMenuExtensionItem[] = [];
