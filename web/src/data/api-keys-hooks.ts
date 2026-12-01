import { useEffect } from "react";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  type ApiKey,
  createApiKey,
  fetchApiKeys,
  fetchRecordGatewayCalls,
  revokeApiKey,
  saveRecordGatewayCalls,
} from "./api-keys-client";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { addPendingWrite, applyPending, nextWriteSequence, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { zeroQueryStatus } from "@/lib/zero-query";
import { useZeroApiKeys, useZeroKeyPrefix, useZeroViewerProfile, type ZeroApiKey, type ZeroViewerProfile } from "@/lib/zero-reads";

export const apiKeyKeys = {
  own: (userId: string) => ["api-keys", userId] as const,
  // Its own root: invalidating the key list must not refetch the switch.
  recordCalls: (userId: string) => ["record-gateway-calls", userId] as const,
};

/** The pending-write key for one account's key list. */
export const apiKeysWriteKey = (userId: string) => `api-keys:${userId}`;
/** The pending-write key for one account's call-record switch. */
export const recordWriteKey = (userId: string) => `record-gateway-calls:${userId}`;

/** One replica key row as the page's shape; the prefix comes from the sync token's answer. */
function apiKeyFromZero(row: ZeroApiKey, keyPrefix: string | undefined): ApiKey {
  /** An ISO date for the page, or null when the row has none. */
  const date = (value: number | null) => (value === null ? null : new Date(value).toISOString());
  return {
    prefix: row.prefix,
    startsWith: `${keyPrefix ?? ""}${row.prefix}`,
    label: row.label,
    createdAt: new Date(row.createdAt).toISOString(),
    lastUsedAt: date(row.lastUsedAt),
    expiresAt: date(row.expiresAt),
    revokedAt: date(row.revokedAt),
    // The list shows no gateway state; the create answer carries it.
    reachesModels: false,
  };
}

/** The signed-in user's keys: the replica's own rows, REST only when it cannot answer. */
export function useApiKeys(userId: string) {
  const keyPrefix = useZeroKeyPrefix();
  const zero = useZeroApiKeys(!!userId);
  const rows = Array.isArray(zero) ? zero : undefined;
  const expired = useWriteExpired(apiKeysWriteKey(userId), rows);
  const rest = useQuery({
    queryKey: apiKeyKeys.own(userId),
    queryFn: /** REST answers when no replica rows are held. */ ({ signal }) => fetchApiKeys(signal),
    enabled: !!userId && (rows === undefined || expired) && zero !== ZERO_PENDING,
  });
  const fromZero = rows !== undefined;
  const base = rows ? rows.map(/** One key row in the page's shape. */ (row) => apiKeyFromZero(row, keyPrefix)) : rest.data;
  // A create or revoke answer stays shown until its commit reaches the replica or its one shot ends.
  const writes = usePendingWrites<ApiKey[] | undefined>(apiKeysWriteKey(userId), rows);
  const data = expired ? applyPending(rest.data ?? base, writes) : applyPending(base, writes);
  return { ...rest, ...(expired ? rest : zeroQueryStatus(fromZero, rest, zero === ZERO_PENDING)), data };
}

/** Creates a key and refreshes the list; the caller keeps the one-time secret. */
export function useCreateApiKey(userId: string, current?: readonly ApiKey[]) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: /** Create through REST; the row follows from its commit. */ ({ label, expiresInDays }: { label: string; expiresInDays: number }) =>
      createApiKey(label, expiresInDays),
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    // The new row joins the cache at once; the refresh is not awaited, so the one-time
    // secret reaches the page even while it hangs, and a failed one still lists the key.
    onSuccess: /** Keep the new key until its commit reaches the replica. */ (created, _vars, context) => {
      /** The new key first, with the rows shown once and this key only once. */
      const apply = (base: ApiKey[] | undefined) => [created.apiKey,
        ...(base ?? current ?? []).filter(/** Drop an earlier copy of this key. */ (key) => key.prefix !== created.apiKey.prefix)];
      const accepted = addPendingWrite<ApiKey[] | undefined>(apiKeysWriteKey(userId), {
        subject: `key:${created.apiKey.prefix}`,
        sequence: context?.sequence,
        apply,
        matches: /** Whether the replica holds this key. */ (replica) => Array.isArray(replica)
          && replica.some(/** The new key is present. */ (row) => (row as ZeroApiKey).prefix === created.apiKey.prefix),
      });
      if (accepted) queryClient.setQueryData<ApiKey[]>(apiKeyKeys.own(userId), apply);
      void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) });
    },
  });
}

/** Revokes a key by prefix and refreshes the list. */
export function useRevokeApiKey(userId: string, current?: readonly ApiKey[]) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: /** Revoke through REST; the row follows from its commit. */ (prefix: string) => revokeApiKey(prefix),
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    // The row leaves the cache at once; the refresh is not awaited, as for create.
    onSuccess: /** Keep the key hidden until its revoke reaches the replica. */ (_done, prefix, context) => {
      /** The revoked key gone from the rows shown. */
      const apply = (base: ApiKey[] | undefined) => (base ?? current ?? []).filter(/** Remove the revoked key. */ (key) => key.prefix !== prefix);
      const accepted = addPendingWrite<ApiKey[] | undefined>(apiKeysWriteKey(userId), {
        subject: `key:${prefix}`,
        sequence: context?.sequence,
        apply,
        matches: /** Whether the replica shows the key revoked; absence can predate its create. */ (replica) =>
          Array.isArray(replica) && replica.some(/** The key is shown revoked. */
            (row) => (row as ZeroApiKey).prefix === prefix && (row as ZeroApiKey).revokedAt !== null,
          ),
      });
      if (accepted) queryClient.setQueryData<ApiKey[]>(apiKeyKeys.own(userId), apply);
      void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) });
    },
  });
}

/** Whether a real replica profile row's call-record switch differs from the one shown before. */
export function recordSupersedes(previous: unknown, replica: unknown): boolean {
  if (!previous || typeof previous !== "object" || !replica || typeof replica !== "object") return false;
  return (previous as ZeroViewerProfile).recordGatewayCalls !== (replica as ZeroViewerProfile).recordGatewayCalls;
}

/** Whether the signed-in user's gateway calls are kept as call records. */
export function useRecordGatewayCalls(userId: string) {
  const zero = useZeroViewerProfile(!!userId);
  const row = zero && typeof zero === "object" && "userId" in zero ? (zero as ZeroViewerProfile) : undefined;
  const held = row?.recordGatewayCalls;
  const expired = useWriteExpired(recordWriteKey(userId), row);
  const rest = useQuery({
    queryKey: apiKeyKeys.recordCalls(userId),
    queryFn: /** REST answers when the profile row is absent. */ ({ signal }) => fetchRecordGatewayCalls(signal),
    enabled: !!userId && (held === undefined || expired) && zero !== ZERO_PENDING,
  });
  const refetchRecord = rest.refetch;
  useEffect(/** Ask REST once when a save outlives its one shot, even over a cached save answer. */ () => {
    if (expired) void refetchRecord();
  }, [expired, refetchRecord]);
  const fromZero = held !== undefined;
  const writes = usePendingWrites<boolean | undefined>(recordWriteKey(userId), row);
  const data = expired ? applyPending(rest.data ?? held, writes) : applyPending(held ?? rest.data, writes);
  return { ...rest, ...(expired ? rest : zeroQueryStatus(fromZero, rest, zero === ZERO_PENDING)), data };
}

/** Saves the call-record switch; the saved value replaces the cached one, and the
 * replica row follows from the same commit when it is connected. */
export function useSaveRecordGatewayCalls(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: /** Save through REST; the row follows from its commit. */ (record: boolean) => saveRecordGatewayCalls(record),
    onMutate: /** The request's start order, so a late answer cannot win. */ () => ({ sequence: nextWriteSequence() }),
    // A read still running may predate the save; cancelled, it cannot land over it.
    onSuccess: /** Keep the saved switch until its commit reaches the replica. */ async (record, _vars, context) => {
      const accepted = addPendingWrite<boolean | undefined>(recordWriteKey(userId), {
        subject: "record",
        sequence: context?.sequence,
        apply: /** The saved switch, whatever row is shown. */ () => record,
        matches: /** Whether the profile row shows this switch. */ (replica) => !!replica && typeof replica === "object"
          && (replica as ZeroViewerProfile).recordGatewayCalls === record,
        supersedes: /** A later row whose switch changed, not an unrelated profile change. */ recordSupersedes,
      });
      await queryClient.cancelQueries({ queryKey: apiKeyKeys.recordCalls(userId) });
      if (accepted) queryClient.setQueryData(apiKeyKeys.recordCalls(userId), record);
    },
  });
}
