"use client";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import type { DeletionSync, Person } from "@/data/people-client";
import { usePeople, useSetPersonRole } from "@/data/people-hooks";
import { formatRelative } from "@/lib/utils";

/** The owner's list of accounts: grant or remove Dev, and watch the deletion sync. */
export function People() {
  const people = usePeople();
  const setRole = useSetPersonRole();

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        A dev sees every run and admin section, and launches only with their own
        provider keys. Only you invite people, change roles, or spend the platform keys.
      </p>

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
                  <div>{person.displayName ?? person.userId}</div>
                  <div className="font-mono text-[10.5px] text-faint">
                    {person.email ?? person.userId}
                  </div>
                </td>
                <td className="px-3 py-2">
                  <Chip tone={person.role === "dev" ? "accent" : "neutral"}>
                    {person.role === "admin" ? "owner" : person.role}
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
