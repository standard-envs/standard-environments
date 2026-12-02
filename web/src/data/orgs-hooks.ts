import { useEffect, useMemo, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { addOrgMember, createOrg, fetchOrgs, linkOrgGithub, removeOrgMember, type Org, type OrgMember, type Orgs } from "./orgs-client";

import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { addPendingWrite, applyPending, nextWriteSequence, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { GITHUB_MEMBERSHIP_MS } from "../../../services/zero/src/queries";
import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { useZeroGithubOrganizations, useZeroGithubOrgs, useZeroNamedOrgs, type ZeroGithubGrant, type ZeroOrg } from "@/lib/zero-reads";

export const orgKeys = {
  own: (userId: string) => ["orgs", userId] as const,
};

/** Orders two ids or names by code unit, as the replica and REST's `COLLATE "C"` both do. */
const byCodeUnit = (left: string, right: string) => (left < right ? -1 : left > right ? 1 : 0);

/** Whether this grant is a fresh Organization grant at *now*, the one rule every client check uses. */
function isFreshOrganizationGrant(grant: ZeroGithubGrant, now: number): boolean {
  return grant.accountType === "Organization" && grant.verifiedAt + GITHUB_MEMBERSHIP_MS > now;
}

/** The pending-write key for one account's org list. */
const orgWriteKey = (userId: string) => `organizations:${userId}`;

/** Lay one write's answered org over the rows shown. */
function applyOrg(base: Orgs | undefined, org: Org): Orgs {
  const orgs = base?.orgs ?? [];
  const next = orgs.some(/** The row this answer replaces. */ (each) => each.name === org.name)
    ? orgs.map(/** The replaced org. */ (each) => (each.name === org.name ? org : each))
    : [...orgs, org];
  return { orgs: [...next].sort(/** The page's org order. */ (left, right) => byCodeUnit(left.name, right.name)), githubOrganizations: base?.githubOrganizations ?? [] };
}

/** One org from the merged rows, if the replica has it. */
function orgAt(replica: unknown, name: string): Org | undefined {
  if (!replica || typeof replica !== "object" || !("orgs" in replica)) return undefined;
  return (replica as Orgs).orgs.find(/** The named org. */ (each) => each.name === name);
}

/** An org's shown fields, for comparing a write's answer with the replica. */
function orgShape(org: Org): string {
  return JSON.stringify([
    org.name, org.displayName, org.githubLogin, org.role,
    org.members.map(/** One member's shown fields. */ (member) => [member.userId, member.displayName, member.role, member.viaGithub]),
  ]);
}

/** Whether the replica shows the org a write answered, field for field. */
function orgLanded(replica: unknown, org: Org): boolean {
  const found = orgAt(replica, org.name);
  return !!found && orgShape(found) === orgShape(org);
}

/** One org as the page lists it, from its named rows and the fresh grants on its installation. */
function orgFromZero(org: ZeroOrg, now: number, viewerId: string, viewerEmail: string | null): Org {
  const named: OrgMember[] = (org.members ?? []).map(/** A named row with its account name. */ (member): OrgMember => ({
    userId: member.userId,
    displayName: member.user?.displayName ?? null,
    email: member.userId === viewerId ? viewerEmail : null,
    role: member.role === "owner" ? "owner" : "member",
    viaGithub: false,
  })).sort(/** Owners first, then account id, as REST orders them. */ (left, right) =>
    left.role === right.role ? byCodeUnit(left.userId, right.userId) : left.role === "owner" ? -1 : 1);
  const held = new Set(named.map(/** A member already listed by name. */ (member) => member.userId));
  const linked: OrgMember[] = (org.githubGrants ?? [])
    .filter(/** A fresh Organization grant not already a named member. */ (grant) => isFreshOrganizationGrant(grant, now) && !held.has(grant.userId))
    .map(/** A GitHub-only member with its account name. */ (grant): OrgMember => ({
      userId: grant.userId,
      displayName: grant.user?.displayName ?? null,
      email: grant.userId === viewerId ? viewerEmail : null,
      role: "member",
      viaGithub: true,
    }))
    .sort(/** REST appends GitHub members by account id. */ (left, right) => byCodeUnit(left.userId, right.userId));
  const role = named.find(/** The viewer's own named row. */ (member) => member.userId === viewerId)?.role ?? "member";
  return {
    name: org.name,
    displayName: org.displayName ?? null,
    githubLogin: org.githubLogin ?? null,
    role,
    members: [...named, ...linked],
  };
}

/** The inputs one page's merged org list is built from. */
export type ZeroOrgsInput = {
  readonly named: readonly ZeroOrg[];
  readonly github: readonly ZeroOrg[];
  readonly grants: readonly ZeroGithubGrant[];
  readonly now: number;
  readonly viewerId: string;
  readonly viewerEmail: string | null;
};

/** The page's orgs from the replica: named orgs and GitHub-only orgs merged, with only fresh grants. */
export function orgsFromZero({named, github, grants, now, viewerId, viewerEmail}: ZeroOrgsInput): Orgs {
  const merged = new Map<string, ZeroOrg>();
  for (const org of named) merged.set(org.name, org);
  for (const org of github) {
    const stillGranted = (org.githubGrants ?? []).some(/** The viewer's own fresh grant on the org's installation. */ (grant) =>
      grant.userId === viewerId && isFreshOrganizationGrant(grant, now));
    if (!merged.has(org.name) && stillGranted) merged.set(org.name, org);
  }
  const suggestions = [...new Set(grants
    .filter(/** A fresh Organization grant the viewer may link. */ (grant) => isFreshOrganizationGrant(grant, now))
    .map(/** The GitHub login the grant names. */ (grant) => grant.accountLogin))].sort(byCodeUnit);
  return {
    orgs: [...merged.values()]
      .sort(/** REST lists the orgs by name. */ (left, right) => byCodeUnit(left.name, right.name))
      .map(/** One org in the page's shape. */ (org) => orgFromZero(org, now, viewerId, viewerEmail)),
    githubOrganizations: suggestions,
  };
}

/** The signed-in user's orgs: the replica answers, REST only when it cannot. */
export function useOrgs(userId: string) {
  const { identity } = useIdentity();
  const enabled = !!userId && capabilitiesFor(identity).canWrite;
  const named = useZeroNamedOrgs(enabled);
  const github = useZeroGithubOrgs(enabled);
  const grants = useZeroGithubOrganizations(enabled);
  const fromZero = Array.isArray(named) && Array.isArray(github) && Array.isArray(grants);
  const zeroPending = enabled && [named, github, grants].some(/** Any org read still starting. */ (rows) => rows === ZERO_PENDING);
  const [now, setNow] = useState(/** The clock the list renders at. */ () => Date.now());
  const verified = useMemo(/** Every grant the page must expire, from the orgs and the suggestions. */ () => {
    const all: ZeroGithubGrant[] = [];
    if (Array.isArray(named)) for (const org of named) all.push(...(org.githubGrants ?? []));
    if (Array.isArray(github)) for (const org of github) all.push(...(org.githubGrants ?? []));
    if (Array.isArray(grants)) all.push(...grants);
    return all;
  }, [named, github, grants]);
  // The nearest grant's 30-day expiry re-renders the list, as REST's read-time check would.
  useEffect(/** Wait once for the nearest grant to stop proving membership. */ () => {
    const expiries = verified
      .filter(/** A grant still fresh when the clock last moved. */ (grant) => grant.verifiedAt + GITHUB_MEMBERSHIP_MS > now)
      .map(/** When this grant stops proving membership. */ (grant) => grant.verifiedAt + GITHUB_MEMBERSHIP_MS);
    if (expiries.length === 0) return;
    const delay = Math.min(...expiries) - Date.now();
    const timer = setTimeout(/** Move the shown clock to the deadline. */ () => setNow(Date.now()), Math.max(0, Math.min(delay, MAX_TIMEOUT_MS)));
    return () => clearTimeout(timer);
  }, [verified, now]);
  const replica = fromZero ? orgsFromZero({ named, github, grants, now, viewerId: userId, viewerEmail: identity.email ?? null }) : undefined;
  // A write's answer stays over the replica until it lands; past its one shot, REST answers.
  const expired = useWriteExpired(orgWriteKey(userId), replica);
  const writes = usePendingWrites<Orgs | undefined>(orgWriteKey(userId), replica);
  const rest = useQuery({
    queryKey: orgKeys.own(userId),
    queryFn: /** REST answers when the replica cannot or a write outlives its one shot. */ ({ signal }) => fetchOrgs(signal),
    enabled: enabled && ((!fromZero && !zeroPending) || expired),
  });
  // A cached REST answer while its refetch is in flight or failed is not newer than the replica.
  const fresh = rest.isSuccess && !rest.isFetching ? rest.data : undefined;
  const base = expired ? (fresh ?? replica ?? rest.data) : (replica ?? rest.data);
  const data = applyPending(base, writes);
  return expired
    ? { ...rest, data }
    : { ...rest, ...(fromZero ? zeroQueryStatus(true, rest) : zeroQueryStatus(false, rest, zeroPending)), data };
}

/** Every org change: run it, keep its answer over the replica until it lands, then refresh. */
export function useOrgChanges(userId: string) {
  const queryClient = useQueryClient();
  const refresh = /** Re-read this user's orgs after a write. */ () => queryClient.invalidateQueries({ queryKey: orgKeys.own(userId) });
  /** Keep one change's answered org until the replica shows it or its one shot ends. */
  function remember(org: Org, sequence?: number) {
    addPendingWrite<Orgs | undefined>(orgWriteKey(userId), {
      subject: `org:${org.name}`,
      sequence,
      apply: /** Replace the answered org in the rows shown. */ (base) => applyOrg(base, org),
      matches: /** Whether the replica shows this answer. */ (replica) => orgLanded(replica, org),
      supersedes: /** A replica answer that moved this org past the expired write. */ (previous, replica) => {
        const before = orgAt(previous, org.name);
        const after = orgAt(replica, org.name);
        return !!after && (!before || orgShape(before) !== orgShape(after));
      },
    });
  }
  return {
    create: useMutation({
      mutationFn: /** Claim the unused name through REST. */ ({ name, displayName }: { name: string; displayName: string | null }) =>
        createOrg(name, displayName),
      onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
      onSuccess: /** Keep the claimed org until the replica lists it. */ (org, _vars, context) => { remember(org, context?.sequence); refresh(); },
    }),
    addMember: useMutation({
      mutationFn: /** Add the member through REST. */ ({ org, email }: { org: string; email: string }) => addOrgMember(org, email),
      onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
      onSuccess: /** Keep the added member until the replica lists them. */ (org, _vars, context) => { remember(org, context?.sequence); refresh(); },
    }),
    removeMember: useMutation({
      mutationFn: /** Remove the member through REST. */ ({ org, userId: member }: { org: string; userId: string }) => removeOrgMember(org, member),
      onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
      onSuccess: /** Keep the removed member out until the replica agrees. */ (org, _vars, context) => { remember(org, context?.sequence); refresh(); },
    }),
    linkGithub: useMutation({
      mutationFn: /** Link or unlink the GitHub Organization through REST. */ ({ org, githubLogin }: { org: string; githubLogin: string | null }) =>
        linkOrgGithub(org, githubLogin),
      onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
      onSuccess: /** Keep the new login until the replica shows it. */ (org, _vars, context) => { remember(org, context?.sequence); refresh(); },
    }),
  };
}
