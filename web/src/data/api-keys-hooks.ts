import { useEffect, useMemo } from "react";

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  type ApiKey,
  type GatewayCallDeletionStatus,
  createApiKey,
  fetchApiKeys,
  fetchGatewayCallDeletion,
  fetchGatewayCallRecords,
  fetchRecordGatewayCalls,
  requestGatewayCallDeletion,
  revokeApiKey,
  saveRecordGatewayCalls,
} from "./api-keys-client";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { isKeyAccessRefused, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { addPendingWrite, applyPending, nextWriteSequence, usePendingWrites, useWriteExpired } from "@/lib/pending-writes";
import { zeroQueryStatus } from "@/lib/zero-query";
import { isZeroRevoked, useZeroApiKeys, useZeroGatewayCallDeletion, useZeroKeyPrefix, useZeroReadRevokedAt, useZeroViewerProfile, type ZeroApiKey, type ZeroViewerProfile } from "@/lib/zero-reads";

export const apiKeyKeys = {
  own: (userId: string) => ["api-keys", userId] as const,
  // Its own root: invalidating the key list must not refetch the switch.
  recordCalls: (userId: string) => ["record-gateway-calls", userId] as const,
  /** The signed-in account's own deletion status. */
  deletion: (userId: string) => ["gateway-call-deletion", userId] as const,
  /** One expanded SE key run's ordered indexed calls. */
  runCalls: (userId: string, prefix: string, runId: string) =>
    ["gateway-run-calls", userId, prefix, runId] as const,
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
    workflowId: row.workflowId ?? null,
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
    mutationFn: /** Create through REST; the row follows from its commit. */ (
      { label, expiresInDays, workflowId }: { label: string; expiresInDays: number; workflowId?: string | null },
    ) => createApiKey(label, expiresInDays, workflowId),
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

/** The newer committed generation wins for every source, with null before the first row. */
export function newestGatewayCallDeletion(
  held: GatewayCallDeletionStatus | undefined,
  incoming: GatewayCallDeletionStatus | undefined,
): GatewayCallDeletionStatus | undefined {
  if (!held) return incoming;
  if (!incoming) return held;
  // Review (#3878), shown invalid: 20261201_gateway_call_deletion bumps generation
  // in a BEFORE UPDATE trigger for every row update, including worker settlement.
  return (incoming.generation ?? -1) > (held.generation ?? -1) ? incoming : held;
}

/** The owner's live deletion row; an unavailable replica uses an event-backed REST read. */
export function useGatewayCallDeletion(userId: string) {
  const client = useQueryClient();
  const key = apiKeyKeys.deletion(userId);
  const zero = useZeroGatewayCallDeletion(userId);
  const providerRevokedAt = useZeroReadRevokedAt();
  const revokedAt = isZeroRevoked(zero) ? zero.zeroReadRevokedAt : undefined;
  const resetting = useZeroRevocationReset(key, revokedAt);
  const replica = useMemo(/** Convert an authorized complete replica answer into the API status. */ (): GatewayCallDeletionStatus | undefined => {
    if (!Array.isArray(zero)) return undefined;
    const row = zero[0];
    if (!row) return { requested: false, pending: false, generation: null };
    if (row.userId !== userId) return undefined;
    return { requested: true, pending: row.pending, generation: row.generation };
  }, [zero, userId]);
  const refused = isKeyAccessRefused(client, key);
  // The provider keeps its revocation boundary after the replica reconnects.
  const fallback = !!userId && (refused || providerRevokedAt !== undefined || (replica === undefined && zero !== ZERO_PENDING));
  useLiveSubjects([fallback && liveSubject.gatewayCallDeletion(userId)], key);
  const rest = useQuery({
    queryKey: key,
    queryFn: /** Read the durable owner status when Zero cannot answer. */ ({ signal }) => fetchGatewayCallDeletion(signal),
    enabled: fallback && !resetting,
    staleTime: 0,
    structuralSharing: /** A late GET cannot overwrite a higher generation held in the cache. */ (old, incoming) =>
      newestGatewayCallDeletion(old as GatewayCallDeletionStatus | undefined, incoming as GatewayCallDeletionStatus),
  });
  const gate = useZeroRevocationGate({ queryKey: key, revokedAt, resetting, enabled: !!userId, rest });
  const blocked = gate.maskCachedData;
  useEffect(/** Keep the same owner's newest replica answer for fallback and racing responses. */ () => {
    if (!replica || blocked || !userId) return;
    const queryKey = apiKeyKeys.deletion(userId);
    const held = client.getQueryData<GatewayCallDeletionStatus>(queryKey);
    if (newestGatewayCallDeletion(held, replica) !== held) client.setQueryData(queryKey, replica);
  }, [client, replica, userId, blocked]);
  const data = blocked || !userId ? undefined : newestGatewayCallDeletion(rest.data, replica);
  const status = zeroQueryStatus(!!replica && !blocked, rest, zero === ZERO_PENDING);
  return { data, ...status, isLoading: gate.awaitingFreshRest || status.isLoading };
}

/** Submit a deletion and merge its committed generation, even if Zero already settled it. */
export function useRequestGatewayCallDeletion(userId: string) {
  const client = useQueryClient();
  const revokedAt = useZeroReadRevokedAt();
  return useMutation({
    mutationFn: requestGatewayCallDeletion,
    onMutate: /** Bind the answer to the initiating account and authorization boundary. */ () => ({ userId, revokedAt }),
    onSuccess: /** Merge the response with any newer durable status and wake REST fallback once. */ (response, _variables, context) => {
      if (!context || context.userId !== userId || context.revokedAt !== revokedAt) return;
      const queryKey = apiKeyKeys.deletion(context.userId);
      if (isKeyAccessRefused(client, queryKey)) return;
      client.setQueryData<GatewayCallDeletionStatus>(queryKey, /** Keep the newest committed generation. */ held => newestGatewayCallDeletion(held, response));
      void client.invalidateQueries({ queryKey });
      void client.invalidateQueries({ queryKey: ["gateway-run-calls", context.userId] });
    },
  });
}

/** One expanded run's ordered calls from `/settings/gateway-calls/records`, kept live via `gateway_calls` and deletion wakes. */
export function useApiKeyRunCalls(userId: string, prefix: string, runId: string, enabled = true) {
  const active = enabled && !!userId && !!prefix && !!runId;
  const queryKey = apiKeyKeys.runCalls(userId, prefix, runId);
  useLiveSubjects(
    [active && liveSubject.gatewayCalls(userId), active && liveSubject.gatewayCallDeletion(userId)],
    queryKey,
  );
  return useInfiniteQuery({
    queryKey,
    initialPageParam: undefined as string | undefined,
    queryFn: /** Read one page of calls in indexed order for this owner, key prefix, and run. */ ({
      pageParam,
      signal,
    }) => fetchGatewayCallRecords({ seKeyPrefix: prefix, runSummaryId: runId, order: "asc", limit: 50, cursor: pageParam }, signal),
    getNextPageParam: /** Continue with the API's opaque keyset cursor while more calls exist. */ (page) =>
      page.nextCursor ?? undefined,
    enabled: active,
    staleTime: 0,
  });
}
