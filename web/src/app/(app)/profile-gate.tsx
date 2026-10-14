"use client";

import type { ReactNode } from "react";

import { signOutAccount } from "@/app/auth/actions";
import { Button } from "@/components/ui/button";
import { useProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

import { Profile } from "./settings/profile";

/** Keep every authenticated page behind profile completion, including existing sessions. */
export function ProfileGate({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const profile = useProfile(identity.userId);
  if (profile.data?.profileComplete) return children;
  return (
    <main className="mx-auto max-w-6xl p-6">
      <div className="flex items-center justify-between gap-4">
        <h1 className="text-xl font-medium">Complete your profile</h1>
        <Button variant="ghost" onClick={() => void signOutAccount()}>Sign out</Button>
      </div>
      <p className="mt-2 text-muted">
        Enter your first name, last name, and LinkedIn profile to continue.
        Your email comes from your sign-in account.
      </p>
      {profile.isPending ? <p role="status" className="mt-4">Loading your profile…</p> : null}
      {profile.isError ? (
        <div role="alert" className="mt-4 space-y-2">
          <p>{profile.error.message}</p>
          <Button onClick={() => void profile.refetch()}>Try again</Button>
        </div>
      ) : profile.data ? <Profile /> : null}
    </main>
  );
}
