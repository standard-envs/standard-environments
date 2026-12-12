"use client";

import { useState } from "react";

import { UNNAMED } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import type { BillingOrganization, BillingRole } from "@/data/organizations-client";
import { useBillingChanges, useBillingMembers, useBillingOrganizations } from "@/data/organizations-hooks";
import { useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";

type Changes = ReturnType<typeof useBillingChanges>;

/** Clears a change's last outcome unless its request is still running, which keeps its button and its result. */
function resetIdle(change: { isPending: boolean; reset: () => void }) {
  if (!change.isPending) change.reset();
}

/** Clears every idle change's last error, so a refusal never outlives the next action. */
function resetChanges(changes: Changes) {
  Object.values(changes).forEach(resetIdle);
}

/** Empties a field once its write lands, but only while it still holds the text that was sent. */
function clearIfSent(set: (update: (current: string) => string) => void, sent: string) {
  return () => set((current) => (current.trim() === sent ? "" : current));
}

/** The billing organizations the account belongs to: create one, accept or decline invitations, and as an owner manage members. */
export function Organizations() {
  const { identity } = useIdentity();
  const organizations = useBillingOrganizations(identity.userId, identity.email);
  const changes = useBillingChanges(identity.userId);
  useMarkContent(queryView(organizations, { keepsData: true }) === "content");
  const [name, setName] = useState("");
  const failure = [...new Set([...Object.values(changes).map((change) => change.error), organizations.error]
    .flatMap((error) => (error ? [error.message] : [])))]
    .join(" · ");
  // A person can be in only one shared organization. Review finding (hide the form when the list read fails), left as is:
  // someone in none can still create one then, and the API refuses a second with its reason.
  const mayCreate = !organizations.isLoading && !organizations.data?.organizations.some(({ kind }) => kind === "shared");
  // One answer at a time, so Accept and Decline never race on the same invitation.
  const answering = changes.accept.isPending || changes.decline.isPending;

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      {mayCreate ? (
        <section data-docs-target="settings-organizations-create" tabIndex={-1} className="surface-card space-y-3 p-4">
          <h2 className="text-[12.5px] font-medium">Create an organization</h2>
          <div className="flex flex-wrap items-end gap-4 text-[12px]">
            <label className="grid gap-1">
              <span className="text-[10.5px] text-faint">Organization name</span>
              <input
                value={name}
                onChange={(event) => { setName(event.target.value); resetIdle(changes.create); }}
                className="input w-64"
              />
            </label>
            <Button
              variant="primary"
              disabled={!name.trim() || changes.create.isPending}
              onClick={() => { resetChanges(changes); changes.create.mutate(name.trim(), { onSuccess: clearIfSent(setName, name.trim()) }); }}
            >
              {changes.create.isPending ? "Creating…" : "Create organization"}
            </Button>
          </div>
        </section>
      ) : null}

      {organizations.data && organizations.data.invitations.length > 0 ? (
        <section data-docs-target="settings-organizations-invitations" tabIndex={-1} className="surface-card space-y-3 p-4">
          <h2 className="text-[12.5px] font-medium">Invitations to you</h2>
          <ul className="divide-y divide-border text-[12px]">
            {organizations.data.invitations.map((invitation) => (
              <li key={invitation.invitationId} className="flex flex-wrap items-center gap-4 py-2">
                <span className="font-medium [overflow-wrap:anywhere]">{invitation.organizationName}</span>
                <span className="text-faint">as {invitation.role}</span>
                <span className="text-faint [overflow-wrap:anywhere]">invited by {invitation.invitedByName ?? UNNAMED}</span>
                <Button
                  size="sm"
                  disabled={answering}
                  onClick={() => { resetChanges(changes); changes.accept.mutate(invitation.invitationId); }}
                  aria-label={`Accept invitation to ${invitation.organizationName}`}
                >
                  Accept
                </Button>
                <Button
                  size="sm"
                  disabled={answering}
                  onClick={() => { resetChanges(changes); changes.decline.mutate(invitation.invitationId); }}
                  aria-label={`Decline invitation to ${invitation.organizationName}`}
                >
                  Decline
                </Button>
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      <section data-docs-target="settings-organizations-members" tabIndex={-1} className="space-y-3">
        {organizations.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null}
        {organizations.data?.organizations.map((organization) => (
          <OrganizationCard key={organization.organizationId} organization={organization} changes={changes} />
        ))}
      </section>

      {failure ? <p role="alert" className="font-mono text-[11px] text-err">{failure}</p> : null}
    </div>
  );
}

/** One organization: its kind and role, and for a shared one its members and invitations, with an owner's controls. */
function OrganizationCard({ organization, changes }: {
  organization: BillingOrganization;
  /** The page's own mutations, so a refusal here shows in its one error line. */
  changes: Changes;
}) {
  const { identity } = useIdentity();
  const shared = organization.kind === "shared";
  // The card shows its members and invitations in full, so each shared one needs its own read: one Zero query, and REST only when the
  // replica cannot answer. Deferring or batching the reads waits for a measured page with many shared organizations (Code rule 12).
  const detail = useBillingMembers(organization.organizationId, shared);
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<BillingRole>("member");
  const owner = organization.role === "owner";
  const id = organization.organizationId;

  return (
    <article className="surface-card space-y-3 p-4" aria-label={`Organization ${organization.name}`}>
      <header className="flex flex-wrap items-baseline gap-3">
        <h2 className="text-[13px] font-medium [overflow-wrap:anywhere]">{organization.name}</h2>
        <span className="text-[11px] text-faint">{organization.kind}</span>
        {organization.role ? <span className="text-[11px] text-faint">{organization.role}</span> : null}
      </header>

      {shared && detail.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null}
      {shared && detail.error ? <p role="alert" className="font-mono text-[11px] text-err">{detail.error.message}</p> : null}

      {shared && detail.data ? (
        <>
          <ul className="divide-y divide-border text-[12px]">
            {detail.data.members.map((member) => (
              <li key={member.userId} className="flex flex-wrap items-center gap-4 py-2">
                <span className={`${member.displayName ? "font-medium" : "text-faint"} [overflow-wrap:anywhere]`}>{member.displayName ?? UNNAMED}</span>
                {owner ? (
                  <select
                    value={member.role}
                    onChange={(event) => {
                      resetChanges(changes);
                      changes.setRole.mutate({ organizationId: id, userId: member.userId, role: event.target.value as BillingRole });
                    }}
                    className="input w-28"
                    aria-label={`Role of ${member.displayName ?? UNNAMED} in ${organization.name}`}
                  >
                    <option value="member">member</option>
                    <option value="owner">owner</option>
                  </select>
                ) : (
                  <span className="text-faint">{member.role}</span>
                )}
                {member.userId === identity.userId || owner ? (
                  <Button
                    variant="danger"
                    size="sm"
                    disabled={changes.removeMember.isPending}
                    onClick={() => { resetChanges(changes); changes.removeMember.mutate({ organizationId: id, userId: member.userId }); }}
                    aria-label={member.userId === identity.userId
                      ? `Leave ${organization.name}`
                      : `Remove ${member.displayName ?? UNNAMED} from ${organization.name}`}
                  >
                    {member.userId === identity.userId ? "Leave" : "Remove"}
                  </Button>
                ) : null}
              </li>
            ))}
          </ul>

          {detail.data.invitations.length > 0 ? (
            <ul className="divide-y divide-border text-[12px]">
              {detail.data.invitations.map((invitation) => (
                <li key={invitation.invitationId} className="flex flex-wrap items-center gap-4 py-2">
                  <span className="[overflow-wrap:anywhere]">{invitation.email}</span>
                  <span className="text-faint">invited as {invitation.role}</span>
                  {owner ? (
                    <Button
                      size="sm"
                      disabled={changes.withdraw.isPending}
                      onClick={() => { resetChanges(changes); changes.withdraw.mutate({ organizationId: id, invitationId: invitation.invitationId }); }}
                      aria-label={`Withdraw invitation to ${invitation.email}`}
                    >
                      Withdraw
                    </Button>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : null}

          {owner ? (
            <div className="flex flex-wrap items-end gap-4 text-[12px]">
              <label className="grid gap-1">
                <span className="text-[10.5px] text-faint">Invite by email</span>
                <input
                  type="email"
                  value={email}
                  onChange={(event) => { setEmail(event.target.value); resetIdle(changes.invite); }}
                  className="input w-64"
                />
              </label>
              <select
                value={role}
                onChange={(event) => setRole(event.target.value as BillingRole)}
                className="input w-28"
                aria-label="Invitation role"
              >
                <option value="member">member</option>
                <option value="owner">owner</option>
              </select>
              <Button
                disabled={!email.trim() || changes.invite.isPending}
                onClick={() => { resetChanges(changes); changes.invite.mutate(
                  { organizationId: id, email: email.trim(), role },
                  { onSuccess: clearIfSent(setEmail, email.trim()) },
                ); }}
              >
                Invite
              </Button>
            </div>
          ) : null}
        </>
      ) : null}
    </article>
  );
}
