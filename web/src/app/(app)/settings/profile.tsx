"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import { type FormEvent, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  PROFILE_FIELDS,
  ProfileRequestError,
  type ProfileDraft,
  type ProfileFieldKey,
} from "@/data/profile-client";
import { useProfile, useWriteProfile } from "@/data/profile-hooks";
import { useIdentity } from "@/lib/identity";

const NAME_FIELDS: readonly ProfileFieldKey[] = ["firstName", "lastName"];

/** The account's own profile: the name others see, links, and the sign-in email. */
export function Profile() {
  const { identity } = useIdentity();
  // Keyed by account, so the local identity switcher never carries one account's edits to another.
  return <ProfileForm key={identity.userId} userId={identity.userId} />;
}

/** The form for one account; its typed fields belong to that account. */
function ProfileForm({ userId }: { userId: string }) {
  const { identity } = useIdentity();
  const profile = useProfile(userId, identity);
  const write = useWriteProfile(userId);
  // Only the fields the user has typed in; the rest show the saved profile.
  const [edited, setEdited] = useState<Partial<ProfileDraft>>({});

  const saved = profile.data;
  useMarkContent(queryView(profile, { keepsData: true }) === "content");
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
          required={spec.required}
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
    <form
      className="mx-auto max-w-6xl space-y-4 p-4"
      onSubmit={(event: FormEvent<HTMLFormElement>) => {
        // Save only after native required-field validation allows submission.
        event.preventDefault();
        write.mutate(draft, {
          onSuccess: () => {
            // Clear local edits so the persisted profile supplies the form values.
            setEdited({});
          },
        });
      }}
    >
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        Runs and contributions are credited to the name you enter here. First and last
        name are required to contribute; GitHub, LinkedIn and website are optional.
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
          {profile.isPending
            ? "Loading…"
            : (saved?.email ?? "No email is available for this account.")}
        </p>
      </section>

      <Button
        variant="primary"
        disabled={!dirty || write.isPending}
        type="submit"
      >
        {write.isPending ? "Saving…" : "Save"}
      </Button>

      {profile.error || unplaced ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {(unplaced ?? profile.error)?.message}
        </p>
      ) : null}
    </form>
  );
}
