"use client";

import Link from "next/link";
import { createContext, useContext, useState, type ReactNode } from "react";

import { useAnalyticsConsent } from "@/components/analytics-consent";
import { Button } from "@/components/ui/button";
import { ONBOARDING_FIELDS, ProfileRequestError, type OnboardingDraft, type Profile } from "@/data/profile-client";
import { useProfile, useWriteProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";

/** New accounts can save names and skip either question without leaving the requested page. */
function WelcomeForm({ userId, profile }: { userId: string; profile: Profile }) {
  const { posthogKey } = useAnalyticsConsent();
  const [edits, setEdits] = useState<Partial<OnboardingDraft>>({});
  const write = useWriteProfile(userId);
  const draft = {
    firstName: edits.firstName ?? profile.firstName ?? "",
    lastName: edits.lastName ?? profile.lastName ?? "",
    building: edits.building ?? "",
    heardAbout: edits.heardAbout ?? "",
  };
  const errors = write.error instanceof ProfileRequestError ? write.error.fieldErrors : {};
  return (
    <form
      aria-label="Welcome"
      className="border-b border-border-soft bg-elev px-4 py-3 text-[13px] sm:px-6"
      onSubmit={/** Save even when both questions are blank. */ (event) => {
        event.preventDefault();
        write.mutate(draft);
      }}
    >
      <p className="mb-2 text-muted">
        <strong className="text-accent">Welcome!</strong> Your name appears on your runs and contributions.
        Leave either question blank to skip it.
        {posthogKey && " If you allow analytics, PostHog adds these answers to your profile."}
      </p>
      <div className="flex flex-wrap items-end gap-3">
        {ONBOARDING_FIELDS.map(/** Show the saved name until the user edits it. */ ({ key, label, required }) => (
          <label key={key} className={required ? "grid min-w-0 flex-1 basis-32 gap-1" : "grid min-w-0 flex-1 basis-64 gap-1"}>
            <span>{label}{!required && <span className="text-muted"> (optional)</span>}</span>
            <input
              type="text"
              className="input w-full min-w-0"
              required={required}
              value={draft[key]}
              disabled={write.isPending}
              aria-invalid={errors[key] ? true : undefined}
              aria-describedby={errors[key] ? `welcome-${key}-error` : undefined}
              onChange={/** Preserve other edits while correcting a field. */ (event) => {
                write.reset();
                setEdits({ ...edits, [key]: event.target.value });
              }}
            />
            {errors[key] && <span role="alert" id={`welcome-${key}-error`} className="text-err">{errors[key]}</span>}
          </label>
        ))}
        <Button variant="primary" disabled={write.isPending} type="submit">{write.isPending ? "Saving…" : "Save"}</Button>
      </div>
      {write.error && !Object.keys(errors).length && <p role="alert" className="mt-2 text-err">{write.error.message}</p>}
    </form>
  );
}

const ProfileDisplayNameContext = createContext<string | undefined>(undefined);

/** Read the saved profile name when `ProfileGate` is mounted above the shell. */
export function useProfileDisplayName(): string | undefined {
  return useContext(ProfileDisplayNameContext);
}

/** Keep the app visible while a new account answers or an incomplete account adds a name. */
export function ProfileGate({ children }: { children: ReactNode }) {
  const { identity } = useIdentity();
  const profile = useProfile(identity.userId, identity);
  const profileName = [profile.data?.firstName, profile.data?.lastName].filter(Boolean).join(" ").trim() || undefined;
  let prompt: ReactNode = null;
  if (profile.data?.onboardingPending) {
    prompt = <WelcomeForm key={identity.userId} userId={identity.userId} profile={profile.data} />;
  } else if (profile.data && !profile.data.profileComplete) {
    prompt = (
      <div role="status" className="border-b border-border-soft bg-elev px-6 py-2 text-[13px]">
        Add your first and last name in{" "}
        <Link href={settingsSectionHref("profile")} className="underline">Settings → Profile</Link>{" "}
        to contribute. You can view everything without them.
      </div>
    );
  }
  return (
    <ProfileDisplayNameContext.Provider value={profileName}>
      {prompt}
      {children}
    </ProfileDisplayNameContext.Provider>
  );
}
