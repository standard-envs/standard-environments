import { useEffect, useState } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { addPendingWrite, applyPending, nextWriteSequence, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { zeroQueryStatus } from "@/lib/zero-query";
import {
  useZeroPeopleAccounts,
  useZeroPeopleInvitations,
  useZeroPeopleState,
  type ZeroPersonAccount,
  type ZeroPersonInvitation,
  type ZeroPeopleState,
} from "@/lib/zero-reads";

import {
  type DeletionSync,
  type Invitation,
  type People,
  type Person,
  changeInvitation,
  fetchInvitations,
  fetchPeople,
  sendInvitation,
  setPersonRole,
} from "./people-client";
import { personNamesKeys } from "./person-names-hooks";

export const peopleKeys = { all: ["people"] as const, invitations: ["people", "invitations"] as const };

/** The pending-write key for the account list. */
export const PEOPLE_WRITES = "people:directory";
/** The pending-write key for the pending-invitation list. */
export const INVITE_WRITES = "people:invitations";

/** Missed reconcile runs before People calls the deletion sync stale. Matches `STALE_AFTER_INTERVALS`. */
export const DELETION_SYNC_STALE_RUNS = 3;

/** When a stored sync becomes stale, or null when it has never run. */
export function deletionDue(checkedAt: string | null, intervalSeconds: number): number | null {
  if (checkedAt === null) return null;
  return Date.parse(checkedAt) + DELETION_SYNC_STALE_RUNS * intervalSeconds * 1000;
}

/** The deletion row the page reads, with `stale` flipped once at `deletionDue`. */
function useLiveDeletionSync(sync: { checkedAt: string | null; intervalSeconds: number; stale?: boolean } | null): DeletionSync | null {
  const due = sync?.checkedAt ? deletionDue(sync.checkedAt, sync.intervalSeconds) : null;
  const [seen, setSeen] = useState(due);
  const [flipped, setFlipped] = useState(false);
  if (seen !== due) {
    setSeen(due);
    setFlipped(false);
  }
  useEffect(() => {
    if (due === null) return;
    const delay = Math.max(0, due - Date.now());
    const timer = window.setTimeout(() => setFlipped(true), delay);
    return () => window.clearTimeout(timer);
  }, [due]);
  if (!sync) return null;
  const stale = sync.checkedAt === null || Boolean(sync.stale) || flipped;
  return { checkedAt: sync.checkedAt, intervalSeconds: sync.intervalSeconds, stale };
}

/** One replica account in the page's shape. */
function personFromZero(row: ZeroPersonAccount): Person {
  return {
    userId: row.userId,
    displayName: row.displayName,
    email: row.email,
    githubUsername: row.githubUsername,
    linkedinUrl: row.linkedinUrl,
    websiteUrl: row.websiteUrl,
    role: row.role as Person["role"],
    isActive: row.isActive,
    createdAt: new Date(row.createdAt).toISOString(),
    hasIdentity: row.hasIdentity,
  };
}

/** One replica invitation in the page's shape. */
function invitationFromZero(row: ZeroPersonInvitation): Invitation {
  return {
    id: row.invitationId,
    email: row.email,
    state: row.state as Invitation["state"],
    expiresAt: new Date(row.expiresAt).toISOString(),
    createdAt: new Date(row.createdAt).toISOString(),
  };
}

/** The deletion facts on the state row, or null when WorkOS is not configured. */
function syncInput(row: ZeroPeopleState): { checkedAt: string | null; intervalSeconds: number } | null {
  if (!row.configured) return null;
  return {
    checkedAt: row.checkedAt === null ? null : new Date(row.checkedAt).toISOString(),
    intervalSeconds: row.intervalSeconds,
  };
}

/** Accounts and deletion status: the replica for the owner, REST when it cannot answer. */
export function usePeople() {
  const accounts = useZeroPeopleAccounts(true);
  const state = useZeroPeopleState(true);
  const accountRows = Array.isArray(accounts) ? accounts : undefined;
  const stateRows = Array.isArray(state) ? state : undefined;
  const refused = accountRows !== undefined && accountRows.length === 0 && stateRows !== undefined && stateRows.length === 0;
  const stateRow = stateRows?.length === 1 ? stateRows[0] : undefined;
  const ownerReady = accountRows !== undefined && accountRows.length > 0 && stateRow !== undefined;
  const expired = useWriteExpired(PEOPLE_WRITES, accountRows);
  const pending = accounts === ZERO_PENDING || state === ZERO_PENDING;
  const fromReplica = !refused && ownerReady && !expired;
  const rest = useQuery({
    queryKey: peopleKeys.all,
    queryFn: ({ signal }) => fetchPeople(signal),
    enabled: !refused && !fromReplica && !pending,
  });
  const syncSource = expired && rest.data
    ? rest.data.deletionSync
    : ownerReady
      ? syncInput(stateRow)
      : rest.data?.deletionSync ?? null;
  const live = useLiveDeletionSync(syncSource);
  const answered = rest.data ? { ...rest.data, deletionSync: live } : undefined;
  /** The list on screen: a refusal, the replica, or the REST answer. */
  const heldPeople = (): People | undefined => {
    if (refused) return { people: [], deletionSync: null };
    if (ownerReady && accountRows) {
      return { people: accountRows.map(personFromZero), deletionSync: live };
    }
    return answered;
  };
  const held = heldPeople();
  const writes = usePendingWrites<People | undefined>(PEOPLE_WRITES, accountRows);
  const data = applyPending(expired ? answered ?? held : held, writes);
  return { ...rest, ...zeroQueryStatus(refused || fromReplica, rest, pending), data };
}

/** Move one account between contributor and dev, then refresh the lists that show the role. */
export function useSetPersonRole() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, role }: { userId: string; role: "contributor" | "dev" }) =>
      setPersonRole(userId, role),
    onMutate: () => ({ sequence: nextWriteSequence() }),
    onSuccess: (person, _vars, context) => {
      // The role label beside a name elsewhere (Owner column) is now stale too.
      /** The changed account, with the role the request returned. */
      const apply = (base: People | undefined) => base && {
        ...base,
        people: base.people.map((row) => row.userId === person.userId ? { ...row, role: person.role } : row),
      };
      const accepted = addPendingWrite<People | undefined>(PEOPLE_WRITES, {
        subject: `role:${person.userId}`,
        sequence: context?.sequence,
        apply,
        matches: (replica) => Array.isArray(replica) && replica.some(
          (row) => (row as ZeroPersonAccount).userId === person.userId && (row as ZeroPersonAccount).role === person.role,
        ),
      });
      if (accepted) queryClient.setQueryData<People>(peopleKeys.all, apply);
      void queryClient.invalidateQueries({ queryKey: personNamesKeys.all });
      return queryClient.invalidateQueries({ queryKey: peopleKeys.all });
    },
  });
}

/** Pending invitations: the stored snapshot for the owner, REST until that snapshot exists. */
export function useInvitations() {
  const accounts = useZeroPeopleAccounts(true);
  const state = useZeroPeopleState(true);
  const invitations = useZeroPeopleInvitations(true);
  const accountRows = Array.isArray(accounts) ? accounts : undefined;
  const stateRows = Array.isArray(state) ? state : undefined;
  const inviteRows = Array.isArray(invitations) ? invitations : undefined;
  const refused = accountRows !== undefined && accountRows.length === 0 && stateRows !== undefined && stateRows.length === 0;
  const stateRow = stateRows?.length === 1 ? stateRows[0] : undefined;
  const synced = accountRows !== undefined && accountRows.length > 0 && stateRow !== undefined && stateRow.invitationsAt !== null && inviteRows !== undefined;
  const expired = useWriteExpired(INVITE_WRITES, inviteRows);
  const pending = accounts === ZERO_PENDING || state === ZERO_PENDING || invitations === ZERO_PENDING;
  const fromReplica = !refused && synced && !expired;
  const rest = useQuery({
    queryKey: peopleKeys.invitations,
    queryFn: ({ signal }) => fetchInvitations(signal),
    enabled: !refused && !fromReplica && !pending,
  });
  /** The invitations on screen: a refusal, the replica, or the REST answer. */
  const heldInvitations = (): Invitation[] | undefined => {
    if (refused) return [];
    if (synced && inviteRows) return inviteRows.map(invitationFromZero);
    return rest.data;
  };
  const held = heldInvitations();
  const writes = usePendingWrites<Invitation[] | undefined>(INVITE_WRITES, inviteRows);
  const data = applyPending(expired ? rest.data ?? held : held, writes);
  return { ...rest, ...zeroQueryStatus(refused || fromReplica, rest, pending), data };
}

/** Send an invitation and refresh the pending list. */
export function useSendInvitation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (email: string) => sendInvitation(email),
    onMutate: () => ({ sequence: nextWriteSequence() }),
    onSuccess: (created, _email, context) => {
      /** The sent invitation first, once. */
      const apply = (base: Invitation[] | undefined) => [
        created,
        ...(base ?? []).filter((row) => row.id !== created.id),
      ];
      const accepted = addPendingWrite<Invitation[] | undefined>(INVITE_WRITES, {
        subject: `invite:${created.id}`,
        sequence: context?.sequence,
        apply,
        matches: (replica) => Array.isArray(replica) && replica.some(
          (row) => (row as ZeroPersonInvitation).invitationId === created.id,
        ),
      });
      if (accepted) queryClient.setQueryData<Invitation[]>(peopleKeys.invitations, apply);
      return queryClient.invalidateQueries({ queryKey: peopleKeys.invitations });
    },
  });
}

/** Resend or revoke one invitation and refresh the pending list. */
export function useChangeInvitation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, action }: { id: string; action: "resend" | "revoke" }) =>
      changeInvitation(id, action),
    onMutate: () => ({ sequence: nextWriteSequence() }),
    onSuccess: (changed, { id, action }, context) => {
      /** A revoke drops the row; a resend replaces it with the answer. */
      const apply = (base: Invitation[] | undefined) => action === "revoke"
        ? (base ?? []).filter((row) => row.id !== id)
        : [changed, ...(base ?? []).filter((row) => row.id !== id)];
      const accepted = addPendingWrite<Invitation[] | undefined>(INVITE_WRITES, {
        subject: `invite:${id}`,
        sequence: context?.sequence,
        apply,
        matches: (replica) => {
          if (!Array.isArray(replica)) return false;
          const row = replica.find((each) => (each as ZeroPersonInvitation).invitationId === id);
          if (action === "revoke") return row === undefined;
          return row !== undefined && (row as ZeroPersonInvitation).expiresAt === Date.parse(changed.expiresAt);
        },
      });
      if (accepted) queryClient.setQueryData<Invitation[]>(peopleKeys.invitations, apply);
      return queryClient.invalidateQueries({ queryKey: peopleKeys.invitations });
    },
  });
}
