"use server";

import { workosEnabled, authConfiguration } from "@/lib/auth-config";

export async function signOutAccount() {
  if (!workosEnabled()) return;
  const { signOut } = await import("@workos-inc/authkit-nextjs");
  await signOut({ returnTo: `${authConfiguration().origin}/auth/signed-out` });
}
