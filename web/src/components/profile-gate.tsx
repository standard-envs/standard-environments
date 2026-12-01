"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import { buttonVariants } from "@/components/ui/button";

import { useProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";

/** Every page is open to view; an account with no name sees a banner, since the
 * API refuses its writes until a first and last name are saved. */
export function ProfileGate({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const profile = useProfile(identity.userId, identity);
  const incomplete = profile.data !== undefined && !profile.data.profileComplete;
  return (
    <>
      {incomplete ? (
        <div role="status" className="border-b border-border-soft bg-elev px-6 py-2 text-[13px]">
          Add your first and last name in{" "}
          <Link href={settingsSectionHref("profile")} className={buttonVariants({ size: "sm" })}>Settings → Profile</Link>{" "}
          to contribute. You can view everything without them.
        </div>
      ) : null}
      {children}
    </>
  );
}
