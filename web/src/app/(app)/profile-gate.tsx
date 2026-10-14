"use client";

import { unstable_rethrow } from "next/navigation";
import { useState, type ReactNode } from "react";

import { signOutAccount } from "@/app/auth/actions";
import { Button } from "@/components/ui/button";
import { useProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

import { Profile } from "./settings/profile";

/** Keep every authenticated page behind profile completion, including existing sessions. */
export function ProfileGate({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const profile = useProfile(identity.userId);
  const [signOutError, setSignOutError] = useState(false);
  const [signingOut, setSigningOut] = useState(false);

  /** Leave redirect handling to Next and let failed sign-outs be retried. */
  async function signOut() {
    setSignOutError(false);
    setSigningOut(true);
    try {
      await signOutAccount();
    } catch (error) {
      unstable_rethrow(error);
      setSignOutError(true);
    } finally {
      setSigningOut(false);
    }
  }

  if (profile.data?.profileComplete) return children;
  return (
    <main className="mx-auto max-w-6xl p-6">
      <div className="flex items-center justify-between gap-4">
        <h1 className="text-xl font-medium">Complete your profile</h1>
        <form action={signOut}>
          <Button variant="ghost" type="submit" disabled={signingOut}>Sign out</Button>
        </form>
      </div>
      {signOutError ? <p role="alert">Could not sign out. Please try again.</p> : null}
      <p className="mt-2 text-muted">
        Enter your first name, last name, and LinkedIn profile to continue.
        Your email comes from your sign-in account.
      </p>
      {profile.isPending ? <p role="status" className="mt-4">Loading your profile…</p> : null}
      {profile.isError ? (
        <div role="alert" className="mt-4 space-y-2">
          <p>{profile.error.message}</p>
          <Button onClick={() => {
            // Retry loading the profile while the protected page stays hidden.
            void profile.refetch();
          }}>Try again</Button>
        </div>
      ) : profile.data ? <Profile /> : null}
    </main>
  );
}
