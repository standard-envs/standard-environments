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
import { useRestAheadOfZero, useZeroApiKeys, useZeroKeyPrefix, useZeroViewerProfile, type ZeroApiKey, type ZeroViewerProfile } from "@/lib/zero-reads";

export const apiKeyKeys = {
  own: (userId: string) => ["api-keys", userId] as const,
  // Its own root: invalidating the key list must not refetch the switch.
  recordCalls: (userId: string) => ["record-gateway-calls", userId] as const,
};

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
  const rest = useQuery({
    queryKey: apiKeyKeys.own(userId),
    queryFn: ({ signal }) => fetchApiKeys(signal),
    enabled: !!userId && rows === undefined && zero !== ZERO_PENDING,
  });
  const fromZero = rows !== undefined;
  // A create or revoke answer stays shown until its commit reaches the replica.
  const restAhead = useRestAheadOfZero(fromZero, rest.dataUpdatedAt, rows);
  const data = rows && !restAhead ? rows.map(/** One key row in the page's shape. */ (row) => apiKeyFromZero(row, keyPrefix)) : rest.data;
  const pending = !fromZero && rest.isPending;
  return {
    ...rest,
    data,
    isPending: pending,
    isLoading: pending,
    isError: !fromZero && rest.isError,
    error: fromZero ? null : rest.error,
  };
}

/** Creates a key and refreshes the list; the caller keeps the one-time secret. */
export function useCreateApiKey(userId: string, current?: readonly ApiKey[]) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ label, expiresInDays }: { label: string; expiresInDays: number }) =>
      createApiKey(label, expiresInDays),
    // The new row joins the cache at once; the refresh is not awaited, so the one-time
    // secret reaches the page even while it hangs, and a failed one still lists the key.
    onSuccess: (created) => {
      // Seed with the rows already shown, so a replica-backed list keeps them and adds the new key once.
      queryClient.setQueryData<ApiKey[]>(apiKeyKeys.own(userId), (keys) => [created.apiKey,
        ...(current ?? keys ?? []).filter((key) => key.prefix !== created.apiKey.prefix)]);
      void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) });
    },
  });
}

/** Revokes a key by prefix and refreshes the list. */
export function useRevokeApiKey(userId: string, current?: readonly ApiKey[]) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (prefix: string) => revokeApiKey(prefix),
    // The row leaves the cache at once; the refresh is not awaited, as for create.
    onSuccess: (_done, prefix) => {
      queryClient.setQueryData<ApiKey[]>(apiKeyKeys.own(userId), (keys) => (current ?? keys ?? []).filter((key) => key.prefix !== prefix));
      void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) });
    },
  });
}

/** One replica profile row's call-record switch, or undefined when no row is held. */
function recordSwitch(zero: unknown): boolean | undefined {
  return zero && typeof zero === "object" && "userId" in zero
    ? (zero as ZeroViewerProfile).recordGatewayCalls
    : undefined;
}

/** Whether the signed-in user's gateway calls are kept as call records. */
export function useRecordGatewayCalls(userId: string) {
  const zero = useZeroViewerProfile(!!userId);
  const held = recordSwitch(zero);
  const rest = useQuery({
    queryKey: apiKeyKeys.recordCalls(userId),
    queryFn: ({ signal }) => fetchRecordGatewayCalls(signal),
    enabled: !!userId && held === undefined && zero !== ZERO_PENDING,
  });
  const fromZero = held !== undefined;
  // A saved switch stays shown until its commit reaches the replica.
  const restAhead = useRestAheadOfZero(fromZero, rest.dataUpdatedAt, zero);
  const data = fromZero && !restAhead ? held : rest.data;
  const pending = !fromZero && rest.isPending;
  return {
    ...rest,
    data,
    isPending: pending,
    isLoading: pending,
    isError: !fromZero && rest.isError,
    error: fromZero ? null : rest.error,
  };
}

/** Saves the call-record switch; the saved value replaces the cached one, and the
 * replica row follows from the same commit when it is connected. */
export function useSaveRecordGatewayCalls(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (record: boolean) => saveRecordGatewayCalls(record),
    // A read still running may predate the save; cancelled, it cannot land over it.
    onSuccess: async (record) => {
      await queryClient.cancelQueries({ queryKey: apiKeyKeys.recordCalls(userId) });
      queryClient.setQueryData(apiKeyKeys.recordCalls(userId), record);
    },
  });
}
