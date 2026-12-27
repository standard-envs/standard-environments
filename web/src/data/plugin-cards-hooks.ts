"use client";

/** The plugin cards and Harbor checks pick: from the replica, with REST while it gives no answer. */
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";

import { useIdentity } from "@/lib/identity";
import { addPendingWrite, applyPending, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import { isZeroRevoked, useZeroPluginCards, useZeroPluginPicks, useZeroPluginRoleSettings, useZeroPluginServiceCredentials, useZeroPluginSettings } from "@/lib/zero-reads";
import { useZeroRestQuery } from "@/lib/zero-revocation-gate";

import { launchOptionsKey } from "./analyses-client";
import { harborPickFromRows, hasPluginServiceCredentials, pluginCardsFromRows, type PluginRows } from "./plugin-cards-zero";
import {
  fetchHarborChecksPick,
  fetchOwnPluginPicks,
  fetchPluginSettings,
  type HarborChecksPick,
  type PluginPick,
  type PluginSettings,
} from "./plugin-settings-client";
import { refinementKeys } from "./refinement-client";

export const PLUGINS_KEY = ["settings", "plugins"] as const;

/** The plugin list REST answered one viewer, in React Query's cache. */
export function pluginCardsKey(userId: string, admin: boolean) {
  return [...PLUGINS_KEY, userId, admin] as const;
}

/** The viewer's Harbor checks settings, kept per person like the plugin picks. */
export function harborChecksPickKey(userId: string) {
  return ["settings", "harbor-checks", userId] as const;
}

const NONE: readonly never[] = [];

// Review finding (a spent card hold takes the whole list from REST), kept: `lib/pending-writes`' expiry reads
// REST until the replica shows the commit, as for every list that holds a write.
/** The pending-write key for one viewer's card saves. */
const cardsWriteKey = (userId: string) => `plugin-cards:${userId}`;
/** The pending-write key for one viewer's Harbor checks saves. */
const harborWriteKey = (userId: string) => `harbor-checks-pick:${userId}`;

// Review finding (saving A, B, A inside the replica's lag can show B between the commits), kept: B was saved,
// and every `lib/pending-writes` consumer matches a replica value this way.
/** What a save writes, the switch and each pick, to tell its commit from the rows before it. */
function savedFields(card: PluginPick & Pick<PluginSettings, "launch" | "roles" | "gateway" | "serviceCredentialPicks">): string {
  /** One pick's saved columns and its route, in a fixed order. */
  const fields = (pick: PluginPick & Pick<PluginSettings, "gateway">) =>
    [pick.agent, pick.model, pick.credentialId, pick.pickedModel, pick.gateway ?? null, Object.entries(pick.agentOptions).toSorted()];
  return JSON.stringify([
    card.launch,
    fields(card),
    (card.roles ?? []).map(/** One role's pick. */ (role) => [role.role, fields(role)]),
    Object.entries(card.serviceCredentialPicks ?? {}).toSorted(),
  ]);
}

/** *cards* with the saved card in place of its earlier self. */
export function withSavedCard(cards: readonly PluginSettings[] | undefined, saved: PluginSettings): readonly PluginSettings[] | undefined {
  return cards?.map(/** The saved card, or another as it is. */ (card) => (card.plugin === saved.plugin ? saved : card));
}

// Review finding (a hold hides another admin's commit until its one shot ends), kept, `holdHarborSave` too:
// the card row carries no version, so a differing replica value may be older than this save, and letting it
// end the hold would flash that older value as current.
/** Keep a card's save answer shown until the replica shows its switch and picks. */
export function holdPluginSave(userId: string, saved: PluginSettings, sequence: number | undefined): boolean {
  /** The saved plugin's card among *cards*. */
  const find = (cards: unknown) => (cards as readonly PluginSettings[] | undefined)?.find(/** Its card. */ (card) => card.plugin === saved.plugin);
  return addPendingWrite<readonly PluginSettings[] | undefined>(cardsWriteKey(userId), {
    subject: saved.plugin,
    sequence,
    apply: /** The saved card in place of the shown one. */ (cards) => withSavedCard(cards, saved),
    matches: /** Whether the replica shows this save, or no longer lists the card at all. */ (replica) => {
      if (replica === undefined) return false;
      const card = find(replica);
      return !card || savedFields(card) === savedFields(saved);
    },
    supersedes: /** A later change to the same card. */ (previous, replica) => {
      const [before, now] = [find(previous), find(replica)];
      return !!before && !!now && savedFields(before) !== savedFields(now);
    },
  });
}

/** Keep a Harbor checks save answer shown until the replica shows its switch and pick. */
export function holdHarborSave(userId: string, saved: HarborChecksPick, sequence: number | undefined): boolean {
  return addPendingWrite<HarborChecksPick | undefined>(harborWriteKey(userId), {
    subject: "harbor-checks",
    sequence,
    apply: /** The saved pick, whatever is shown. */ () => saved,
    matches: /** Whether the replica shows this save. */ (replica) => !!replica && savedFields(replica as HarborChecksPick) === savedFields(saved),
    supersedes: /** A later change to the pick or switch. */ (previous, replica) =>
      !!previous && !!replica && savedFields(previous as HarborChecksPick) !== savedFields(replica as HarborChecksPick),
  });
}

/** The replica's answer, or REST's while it gives none, with each save it has not shown laid over it. */
function useReplicaOrRest<Data>(
  writeKey: string,
  replica: Data | undefined,
  waiting: boolean,
  revokedAt: number | undefined,
  enabled: boolean,
  query: { queryKey: readonly unknown[]; queryFn: (context: { signal: AbortSignal }) => Promise<Data> },
) {
  // A save that outlives its one shot asks REST until the replica shows its commit.
  const expired = useWriteExpired(writeKey, replica);
  const { rest, gate, resetting } = useZeroRestQuery(query, {
    enabled, fromZero: replica !== undefined, fallback: (replica === undefined || expired) && !waiting, revokedAt,
  });
  const { refetch } = rest;
  useEffect(/** Ask REST once when a save outlives its one shot, even over a cached answer. */ () => {
    if (expired && enabled && !resetting) void refetch();
  }, [expired, enabled, resetting, refetch]);
  // A save's answer stays shown until its commit reaches the replica or its one shot ends.
  const writes = usePendingWrites<Data | undefined>(writeKey, replica);
  // Review finding (a failed expiry read keeps the saved answer over a newer replica row), kept: preferring
  // the replica would show the pre-save card when the commit never arrived; every `pending-writes` consumer
  // reads this way, and the page says the read failed.
  // An unanswered replica read shows no cached REST answer: a form copies what it is first given.
  const visibleRest = gate.maskCachedData ? undefined : rest.data;
  const answered = expired ? (visibleRest ?? replica) : (replica ?? visibleRest);
  const shown = waiting || (gate.maskCachedData && replica === undefined) ? undefined : answered;
  const pending = waiting || (gate.awaitingFreshRest && replica === undefined);
  return { ...zeroQueryStatus(replica !== undefined && !expired && !gate.refusalError, rest, pending), data: gate.refusalError ? undefined : applyPending<Data | undefined>(shown, writes) };
}

/** Every plugin row the viewer's replica holds, once each read it needs has answered. */
function usePluginRows(admin: boolean, enabled: boolean, serviceOwner?: string): PluginRows | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined {
  const cards = useZeroPluginCards(enabled);
  const picks = useZeroPluginPicks(enabled);
  const needsServiceCredentials = !!serviceOwner && Array.isArray(cards) && hasPluginServiceCredentials(cards);
  const credentials = useZeroPluginServiceCredentials(serviceOwner ?? "", enabled && needsServiceCredentials);
  const settings = useZeroPluginSettings(enabled && admin);
  const roles = useZeroPluginRoleSettings(enabled && admin);
  return useMemo(/** One read REST must answer sends the whole join there. */ () => {
    const shared = admin ? [settings, roles] : [];
    const serviceCredentials = needsServiceCredentials ? credentials : NONE;
    const reads = [cards, picks, serviceCredentials, ...shared];
    const revoked = reads.filter(isZeroRevoked);
    if (revoked.length > 0) return { zeroReadRevokedAt: Math.max(...revoked.map(/** Extract each withdrawal timestamp. */ (item) => item.zeroReadRevokedAt)) };
    if (reads.some(/** Failed or off. */ (read) => !Array.isArray(read) && read !== ZERO_PENDING)) return undefined;
    if (!Array.isArray(cards) || !Array.isArray(picks) || !Array.isArray(serviceCredentials)) return ZERO_PENDING;
    if (!admin) return { cards, picks, serviceCredentials, settings: NONE, roles: NONE };
    return Array.isArray(settings) && Array.isArray(roles) ? { cards, picks, serviceCredentials, settings, roles } : ZERO_PENDING;
  }, [admin, cards, picks, settings, roles, credentials, needsServiceCredentials]);
}

/** The plugin cards the viewer is listed; `enabled` false reads nothing yet. */
export function usePluginCards(enabled = true) {
  const { identity, capabilities } = useIdentity();
  const admin = capabilities.isAdmin;
  const rows = usePluginRows(admin, enabled, identity.userId);
  const revokedAt = isZeroRevoked(rows) ? rows.zeroReadRevokedAt : undefined;
  const replica = useMemo(/** The cards as REST would answer them. */ () => rows && rows !== ZERO_PENDING && !isZeroRevoked(rows)
    ? pluginCardsFromRows(rows, { userId: identity.userId, admin }) : undefined, [rows, identity.userId, admin]);
  return useReplicaOrRest<readonly PluginSettings[]>(cardsWriteKey(identity.userId), replica, rows === ZERO_PENDING, revokedAt, enabled, {
    queryKey: pluginCardsKey(identity.userId, admin),
    queryFn: /** REST's list for this viewer. */ ({ signal }) => (admin ? fetchPluginSettings(signal) : fetchOwnPluginPicks(signal)),
  });
}

/** Read again what the API works out from the cards: who may start a job, and what a workflow's roles run on. */
export function rereadPluginAnswers(client: QueryClient, userId: string, role: string): void {
  void client.invalidateQueries({ queryKey: launchOptionsKey(userId, role) });
  void client.invalidateQueries({ queryKey: refinementKeys.allCredentials(userId) });
}

/** Read those answers again when a card's switch or the viewer's own pick changes in another tab. A page calls it
 * once, above everything that shows them, so a change sends each read once. */
export function useFollowPlugins(enabled: boolean): void {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const cards = useZeroPluginCards(enabled);
  const picks = useZeroPluginPicks(enabled);
  useEffect(() => {
    if (cards === ZERO_PENDING || picks === ZERO_PENDING) return;
    if (Array.isArray(cards) || Array.isArray(picks)) rereadPluginAnswers(client, identity.userId, identity.role);
  }, [client, cards, picks, identity.userId, identity.role]);
}

/** The viewer's Harbor checks pick and switch. */
export function useHarborChecksPick() {
  const { identity, capabilities } = useIdentity();
  const admin = capabilities.isAdmin;
  const rows = usePluginRows(admin, true);
  const revokedAt = isZeroRevoked(rows) ? rows.zeroReadRevokedAt : undefined;
  const replica = useMemo(/** The pick as REST would answer it. */ () => rows && rows !== ZERO_PENDING && !isZeroRevoked(rows)
    ? harborPickFromRows(rows, { userId: identity.userId, admin }) : undefined, [rows, identity.userId, admin]);
  return useReplicaOrRest<HarborChecksPick>(harborWriteKey(identity.userId), replica, rows === ZERO_PENDING, revokedAt, true, {
    queryKey: harborChecksPickKey(identity.userId),
    queryFn: /** REST's pick for this viewer. */ ({ signal }) => fetchHarborChecksPick(signal),
  });
}
