"use client";

import { useState } from "react";

import { UNNAMED } from "@/components/person-name";
import { Button } from "@/components/ui/button";
import type { Org } from "@/data/orgs-client";
import { useOrgChanges, useOrgs } from "@/data/orgs-hooks";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { SITE_NAME } from "@/lib/site";

/** The task identifier shape `OrgCreate` accepts; `..` is refused too. */
const ORG_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

/** Clears every org change's last error, so a refusal never outlives the next action. */
function resetChanges(changes: ReturnType<typeof useOrgChanges>) {
  for (const change of [changes.create, changes.addMember, changes.removeMember, changes.linkGithub, changes.deleteOrg]) change.reset();
}

/** The orgs the user publishes tasks under: claim one, manage members, link GitHub. */
export function Organizations() {
  const { identity } = useIdentity();
  const { canWrite } = capabilitiesFor(identity);
  const orgs = useOrgs(identity.userId);
  const changes = useOrgChanges(identity.userId);
  const [name, setName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const linked = new Set((orgs.data?.orgs ?? []).map((org) => org.githubLogin?.toLowerCase()));
  const named = new Set((orgs.data?.orgs ?? []).map((org) => org.name));
  // An org already named after the login (a link that failed) is linked from its card.
  const unlinked = (orgs.data?.githubOrganizations ?? []).filter(
    (login) => !linked.has(login.toLowerCase()) && !named.has(login.toLowerCase()),
  );
  const failure = [changes.create.error, changes.addMember.error, changes.removeMember.error, changes.linkGithub.error, changes.deleteOrg.error, orgs.error]
    .filter((error) => error)
    .map((error) => error?.message)
    .join(" · ");

  /** Claims an org named after a connected GitHub Organization, then links the two. */
  async function adoptGithub(login: string) {
    resetChanges(changes);
    const org = await changes.create.mutateAsync({ name: login.toLowerCase(), displayName: login });
    await changes.linkGithub.mutateAsync({ org: org.name, githubLogin: login });
  }

  return (
    <div className="mx-auto max-w-6xl space-y-4 p-4">
      <p className="max-w-3xl text-[13px] leading-relaxed text-muted">
        A task published as <code>org/name</code> belongs to its org, and only the org&apos;s members
        may publish under it. Create one here; a contributor&apos;s first task published under an unused org
        name also creates one. Owners add members here, or link a GitHub organization so everyone in it is a
        member.
      </p>

      {canWrite ? (
        <section data-docs-target="settings-organizations-create" tabIndex={-1} className="surface-card space-y-3 p-4">
          <h2 className="text-[12.5px] font-medium">Create an org</h2>
          <div className="flex flex-wrap items-end gap-4 text-[12px]">
            <label className="grid gap-1">
              <span className="text-[10.5px] text-faint">Name, as tasks write it</span>
              <input
                value={name}
                maxLength={128}
                placeholder={SITE_NAME.toLowerCase().replaceAll(" ", "-")}
                onChange={(event) => { setName(event.target.value); changes.create.reset(); }}
                className="input w-56"
              />
            </label>
            <label className="grid gap-1">
              <span className="text-[10.5px] text-faint">Display name</span>
              <input
                value={displayName}
                maxLength={200}
                placeholder={SITE_NAME}
                onChange={(event) => setDisplayName(event.target.value)}
                className="input w-56"
              />
            </label>
            <Button
              variant="primary"
              disabled={!ORG_NAME.test(name.trim()) || name.includes("..") || changes.create.isPending}
              onClick={() => { resetChanges(changes); changes.create.mutate(
                { name: name.trim(), displayName: displayName.trim() || null },
                { onSuccess: () => { setName(""); setDisplayName(""); } },
              ); }}
            >
              {changes.create.isPending ? "Creating…" : "Create org"}
            </Button>
          </div>
          {unlinked.length > 0 ? (
            <div className="space-y-1 text-[12px]">
              <p className="text-[11.5px] text-faint">GitHub organizations you connected under Repositories:</p>
              <ul className="flex flex-wrap gap-2">
                {unlinked.map((login) => (
                  <li key={login}>
                    <Button
                      size="sm"
                      disabled={changes.create.isPending || changes.linkGithub.isPending}
                      onClick={() => void adoptGithub(login).catch(() => undefined)}
                    >
                      Create org from {login}
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </section>
      ) : null}

      <section data-docs-target="settings-organizations-members" tabIndex={-1} className="space-y-3">
        {orgs.isLoading ? <p className="text-[11.5px] text-faint">Loading…</p> : null}
        {orgs.data && orgs.data.orgs.length === 0 ? (
          <p className="text-[11.5px] text-faint">
            You belong to no orgs yet. Create one above.
          </p>
        ) : null}
        {orgs.data?.orgs.map((org) => (
          <OrgCard key={org.name} org={org} githubOrganizations={orgs.data.githubOrganizations} changes={changes} />
        ))}
      </section>

      {failure ? <p role="alert" className="font-mono text-[11px] text-err">{failure}</p> : null}
    </div>
  );
}

/** One org: its members, and for an owner the controls that change them. */
function OrgCard({
  org,
  githubOrganizations,
  changes,
}: {
  org: Org;
  githubOrganizations: readonly string[];
  /** The page's own mutations, so a refusal here shows in its one error line. */
  changes: ReturnType<typeof useOrgChanges>;
}) {
  const { identity } = useIdentity();
  const [email, setEmail] = useState("");
  const owner = org.role === "owner";

  return (
    <article className="surface-card space-y-3 p-4" aria-label={`Org ${org.name}`}>
      <header className="flex flex-wrap items-baseline gap-3">
        <h2 className="text-[13px] font-medium">{org.displayName ?? org.name}</h2>
        <code className="text-[11.5px] text-muted">{org.name}</code>
        <span className="text-[11px] text-faint">{owner ? "owner" : "member"}</span>
        {org.githubLogin ? <span className="text-[11px] text-faint">linked to GitHub {org.githubLogin}</span> : null}
        {/* Review note (org-delete): no confirmation, the principal's call, since Create org
            remakes the org; one pending flag disables every card's delete, as Remove does. */}
        {owner ? (
          <Button
            variant="danger"
            size="sm"
            className="ml-auto"
            disabled={changes.deleteOrg.isPending}
            onClick={() => { resetChanges(changes); changes.deleteOrg.mutate({ org: org.name }); }}
            aria-label={`Delete org ${org.name}`}
          >
            Delete org
          </Button>
        ) : null}
      </header>

      <ul className="divide-y divide-border text-[12px]">
        {org.members.map((member) => (
          <li key={member.userId} className="flex flex-wrap items-center gap-4 py-2">
            <span className={member.displayName ? "font-medium" : "text-faint"}>{member.displayName ?? UNNAMED}</span>
            {member.email ? <span className="text-faint">{member.email}</span> : null}
            <span className="text-faint">{member.viaGithub ? "member through GitHub" : member.role}</span>
            {owner && !member.viaGithub && member.userId !== identity.userId ? (
              <Button
                variant="danger"
                size="sm"
                disabled={changes.removeMember.isPending}
                onClick={() => { resetChanges(changes); changes.removeMember.mutate({ org: org.name, userId: member.userId }); }}
                aria-label={`Remove ${member.displayName ?? UNNAMED} from ${org.name}`}
              >
                Remove
              </Button>
            ) : null}
          </li>
        ))}
      </ul>

      {owner ? (
        <div className="flex flex-wrap items-end gap-4 text-[12px]">
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">Add a member by email</span>
            <input
              type="email"
              value={email}
              onChange={(event) => { setEmail(event.target.value); changes.addMember.reset(); }}
              className="input w-64"
            />
          </label>
          <Button
            disabled={!email.trim() || changes.addMember.isPending}
            onClick={() => { resetChanges(changes); changes.addMember.mutate(
              { org: org.name, email: email.trim() },
              { onSuccess: () => setEmail("") },
            ); }}
          >
            Add member
          </Button>
          {/* Review note (PR 811): after a GitHub App reinstall (new installation, same
              login) the owner unlinks and links again; reinstalls are rare. */}
          <label className="grid gap-1">
            <span className="text-[10.5px] text-faint">GitHub organization</span>
            <select
              value={org.githubLogin ?? ""}
              disabled={changes.linkGithub.isPending}
              onChange={(event) => { resetChanges(changes); changes.linkGithub.mutate({ org: org.name, githubLogin: event.target.value || null }); }}
              className="input w-56"
              aria-label={`GitHub organization for ${org.name}`}
            >
              <option value="">Not linked</option>
              {org.githubLogin && !githubOrganizations.some((login) => login.toLowerCase() === org.githubLogin?.toLowerCase()) ? (
                <option value={org.githubLogin}>{org.githubLogin}</option>
              ) : null}
              {githubOrganizations.map((login) => (
                <option key={login} value={login}>{login}</option>
              ))}
            </select>
          </label>
        </div>
      ) : null}
    </article>
  );
}
