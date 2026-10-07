"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  PROFILE_FIELDS,
  ProfileRequestError,
  type ProfileDraft,
  type ProfileFieldKey,
} from "@/data/profile-client";
import { useProfile, useSyncProfileEmail, useWriteProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

const NAME_FIELDS: readonly ProfileFieldKey[] = ["firstName", "lastName"];

/** The account's own profile: the name others see, links, and the sign-in email. */
export function Profile() {
  const { identity } = useIdentity();
  // Keyed by account, so the local identity switcher never carries one account's edits to another.
  return <ProfileForm key={identity.userId} userId={identity.userId} />;
}

/** The form for one account; its typed fields and its one email sync belong to that account. */
function ProfileForm({ userId }: { userId: string }) {
  const profile = useProfile(userId);
  const write = useWriteProfile(userId);
  const sync = useSyncProfileEmail(userId);
  // Only the fields the user has typed in; the rest show the saved profile.
  const [edited, setEdited] = useState<Partial<ProfileDraft>>({});

  // One WorkOS lookup per visit, and only for an account with no stored email.
  const syncAsked = useRef(false);
  const syncEmail = sync.mutate;
  const emailMissing = profile.data?.email === null;
  useEffect(() => {
    if (!emailMissing || syncAsked.current) return;
    syncAsked.current = true;
    syncEmail();
  }, [emailMissing, syncEmail]);

  const saved = profile.data;
  const draft = Object.fromEntries(
    PROFILE_FIELDS.map((field) => [field.key, edited[field.key] ?? saved?.[field.key] ?? ""]),
  ) as ProfileDraft;
  const dirty =
    saved !== undefined &&
    PROFILE_FIELDS.some((field) => draft[field.key] !== (saved[field.key] ?? ""));
  const refusals = write.error instanceof ProfileRequestError ? write.error.fieldErrors : {};
  const unplaced = write.error && Object.keys(refusals).length === 0 ? write.error : null;

  const field = (key: ProfileFieldKey) => {
    const spec = PROFILE_FIELDS.find((each) => each.key === key)!;
    const refusal = refusals[key];
    return (
      <label key={key} className="grid gap-1">
        <span className="text-[10.5px] text-faint">{spec.label}</span>
        <input
          type="text"
          placeholder={spec.placeholder}
          disabled={profile.isLoading || write.isPending}
          value={draft[key]}
          aria-invalid={refusal ? true : undefined}
          aria-describedby={refusal ? `profile-${key}-refusal` : undefined}
          onChange={(event) => {
            write.reset();
            setEdited((current) => ({ ...current, [key]: event.target.value }));
          }}
          className="input w-72 max-w-full"
        />
        {refusal ? (
          <span id={`profile-${key}-refusal`} className="text-[11px] text-err">
            {refusal}
          </span>
        ) : null}
      </label>
    );
  };

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Runs and contributions are credited to the name you enter here. Every field
        is optional.
      </p>

      <section className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Name</h2>
        <div className="flex flex-wrap items-start gap-4 text-[12px]">
          {NAME_FIELDS.map(field)}
        </div>
        <p className="max-w-3xl text-[11.5px] text-faint">
          Your name is shown to every signed-in member: on runs you launch and on
          dataset leaderboards.
        </p>
      </section>

      <section className="surface-card space-y-3 p-4">
        <h2 className="text-[12.5px] font-medium">Links</h2>
        <div className="flex flex-wrap items-start gap-4 text-[12px]">
          {PROFILE_FIELDS.filter((each) => !NAME_FIELDS.includes(each.key)).map((each) =>
            field(each.key),
          )}
        </div>
        <p className="max-w-3xl text-[11.5px] text-faint">
          Only you and the admin see your links and your email.
        </p>
      </section>

      <section className="surface-card space-y-1 p-4 text-[12px]">
        <h2 className="text-[12.5px] font-medium">Sign-in email</h2>
        <p className={saved?.email ? "font-mono text-[11.5px]" : "text-[11.5px] text-faint"}>
          {saved === undefined || (emailMissing && !sync.isSuccess && !sync.isError)
            ? "Loading…"
            : (saved.email ?? "No email is available for this account.")}
        </p>
      </section>

      <Button
        variant="primary"
        disabled={!dirty || write.isPending}
        onClick={() => write.mutate(draft, { onSuccess: () => setEdited({}) })}
      >
        {write.isPending ? "Saving…" : "Save"}
      </Button>

      {profile.error || unplaced ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {(unplaced ?? profile.error)?.message}
        </p>
      ) : null}
    </div>
  );
}
