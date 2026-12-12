"use client";

import { queryView, useMarkContent } from "@/lib/page-reads";
import Link from "next/link";

import { type FormEvent, useState } from "react";

import { Button } from "@/components/ui/button";
import { UNNAMED } from "@/components/person-name";
import { Chip } from "@/components/ui/chip";
import type { DeletionSync, Person } from "@/data/people-client";
import {
  useChangeInvitation,
  useInvitations,
  usePeople,
  useSendInvitation,
  useSetPersonRole,
} from "@/data/people-hooks";
import { roleLabel, useIdentity } from "@/lib/identity";
import { formatRelative } from "@/lib/utils";

/** The owner's list of accounts: grant or remove Dev, and watch the deletion sync. */
export function People({ openSignUp }: { openSignUp: boolean }) {
  const { isDevelopment } = useIdentity();
  const people = usePeople();
  const setRole = useSetPersonRole();
  useMarkContent(queryView(people, { keepsData: true }) === "content");

  let accessNotice: string | null = null;
  if (!isDevelopment) {
    if (openSignUp) accessNotice = "Anyone can sign up. ";
    else accessNotice = "Access is by invitation. ";
  }

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        {accessNotice}
        A dev sees every run and admin section, and launches only
        with their own provider keys. Only you send WorkOS invitations from People,
        change roles, or spend the owner&apos;s keys.
      </p>

      <p className="text-[13px] text-muted">
        {isDevelopment ? "Local development sign-in is active; WorkOS names and emails are not synchronized. " : ""}
        <Link className="underline" href="/settings?section=profile">Edit your profile</Link>
        {" to update your name and links."}
      </p>

      <Invitations />

      {people.data ? <DeletionSyncStatus sync={people.data.deletionSync} /> : null}

      <section className="surface-card overflow-x-auto">
        <table aria-label="People" className="w-full text-left text-[12px]">
          <thead className="text-[10.5px] uppercase tracking-wide text-faint">
            <tr>
              <th className="px-3 py-2 font-medium">Account</th>
              <th className="px-3 py-2 font-medium">Role</th>
              <th className="px-3 py-2 font-medium">Joined</th>
              <th className="px-3 py-2 font-medium">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {people.data?.people.map((person) => (
              <tr key={person.userId} className="border-t border-border">
                <td className="px-3 py-2">
                  <div className={person.displayName ? undefined : "text-faint"}>
                    {person.displayName ?? UNNAMED}
                  </div>
                  <div className="font-mono text-[10.5px] text-faint">
                    {person.email ?? (person.hasIdentity ? "no email" : "no WorkOS account")}
                  </div>
                  <PersonLinks person={person} />
                </td>
                <td className="px-3 py-2">
                  <Chip tone={person.role === "dev" ? "accent" : "neutral"}>
                    {roleLabel(person.role)}
                  </Chip>
                  {person.isActive ? null : <Chip tone="warn">inactive</Chip>}
                </td>
                <td className="px-3 py-2 text-muted">{formatRelative(person.createdAt)}</td>
                <td className="px-3 py-2 text-right">
                  <RoleAction
                    person={person}
                    pending={setRole.isPending && setRole.variables?.userId === person.userId}
                    onSet={(role) => setRole.mutate({ userId: person.userId, role })}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {people.isLoading ? (
          <p role="status" className="p-3 text-[11.5px] text-faint">
            Loading…
          </p>
        ) : null}
      </section>

      {people.error || setRole.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {(setRole.error ?? people.error)?.message}
        </p>
      ) : null}
    </div>
  );
}

/** The links an account saved in its profile; the API stores only `https` ones. */
function PersonLinks({ person }: { person: Person }) {
  const links = [
    ["GitHub", person.githubUsername && `https://github.com/${person.githubUsername}`],
    ["LinkedIn", person.linkedinUrl],
    ["Website", person.websiteUrl],
  ].filter((link): link is [string, string] => Boolean(link[1]));
  if (links.length === 0) return null;
  return (
    <div className="flex gap-2 text-[10.5px]">
      {links.map(([label, href]) => (
        <a key={label} href={href} target="_blank" rel="noopener noreferrer" className="text-accent">
          {label}
        </a>
      ))}
    </div>
  );
}

/** Invite by email through WorkOS; the friend signs in with a code, Google or GitHub. */
function Invitations() {
  const invitations = useInvitations();
  const send = useSendInvitation();
  const change = useChangeInvitation();
  const [email, setEmail] = useState("");

  function submit(event: FormEvent) {
    event.preventDefault();
    send.mutate(email.trim(), { onSuccess: () => setEmail("") });
  }

  return (
    <section className="surface-card space-y-3 p-4">
      <h2 className="text-[12.5px] font-medium">Invite someone</h2>
      <p className="text-[11.5px] text-muted">Invitations send a sign-up link and grant no extra role.</p>
      <form onSubmit={submit} className="flex flex-wrap items-end gap-2 text-[12px]">
        <label className="grid gap-1">
          <span className="text-[10.5px] text-faint">Email</span>
          <input
            type="email"
            required
            value={email}
            disabled={send.isPending}
            onChange={(event) => {
              send.reset();
              setEmail(event.target.value);
            }}
            className="input w-72"
          />
        </label>
        <Button type="submit" variant="primary" disabled={send.isPending || email.trim() === ""}>
          {send.isPending ? "Sending…" : "Invite"}
        </Button>
      </form>
      {send.isSuccess ? (
        <p role="status" className="text-[11.5px] text-faint">
          Invitation sent to {send.data.email}.
        </p>
      ) : null}
      {invitations.data && invitations.data.length > 0 ? (
        <ul aria-label="Pending invitations" className="divide-y divide-border text-[12px]">
          {invitations.data.map((each) => {
            const busy = change.isPending && change.variables?.id === each.id;
            return (
              <li key={each.id} className="flex items-center justify-between gap-2 py-2">
                <span>
                  {each.email}
                  <span className="ml-2 text-[10.5px] text-faint">
                    expires {new Date(each.expiresAt).toLocaleDateString()}
                  </span>
                </span>
                <span className="flex gap-1">
                  <Button size="sm" disabled={busy} onClick={() => change.mutate({ id: each.id, action: "resend" })}>
                    Resend
                  </Button>
                  <Button size="sm" variant="ghost" disabled={busy} onClick={() => change.mutate({ id: each.id, action: "revoke" })}>
                    Revoke
                  </Button>
                </span>
              </li>
            );
          })}
        </ul>
      ) : invitations.isSuccess ? (
        <p className="text-[11.5px] text-faint">No pending invitations.</p>
      ) : null}
      {send.error || change.error || invitations.error ? (
        <p role="alert" className="font-mono text-[11px] text-err">
          {(send.error ?? change.error ?? invitations.error)?.message}
        </p>
      ) : null}
    </section>
  );
}

function RoleAction({
  person,
  pending,
  onSet,
}: {
  person: Person;
  pending: boolean;
  onSet: (role: "contributor" | "dev") => void;
}) {
  if (person.role === "contributor") {
    return (
      <Button size="sm" disabled={pending} onClick={() => onSet("dev")}>
        Make dev
      </Button>
    );
  }
  if (person.role === "dev") {
    return (
      <Button size="sm" variant="ghost" disabled={pending} onClick={() => onSet("contributor")}>
        Remove dev
      </Button>
    );
  }
  return null;
}

function DeletionSyncStatus({ sync }: { sync: DeletionSync | null }) {
  if (sync === null) {
    return (
      <p role="status" className="text-[11.5px] text-faint">
        No WorkOS application is configured, so there are no account deletions to sync.
      </p>
    );
  }
  const minutes = Math.round(sync.intervalSeconds / 60);
  if (!sync.stale) {
    return (
      <p role="status" className="text-[11.5px] text-faint">
        Account deletions from WorkOS last synced {formatRelative(sync.checkedAt!)}; the
        sync runs every {minutes} minutes.
      </p>
    );
  }
  return (
    <p role="status" className="text-[11.5px] text-warn">
      {sync.checkedAt === null
        ? "The WorkOS deletion sync has never run."
        : `The WorkOS deletion sync last ran ${formatRelative(sync.checkedAt)}, more than three runs late.`}{" "}
      Someone you delete in WorkOS keeps access here until it runs.
    </p>
  );
}
