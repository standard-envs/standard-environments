import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { type ApiKey, createApiKey, fetchApiKeys, revokeApiKey } from "./api-keys-client";

export const apiKeyKeys = {
  own: (userId: string) => ["api-keys", userId] as const,
};

/** The signed-in user's keys, cached per user. */
export function useApiKeys(userId: string) {
  return useQuery({
    queryKey: apiKeyKeys.own(userId),
    queryFn: ({ signal }) => fetchApiKeys(signal),
  });
}

/** Creates a key and refreshes the list; the caller keeps the one-time secret. */
export function useCreateApiKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ label, expiresInDays }: { label: string; expiresInDays: number }) =>
      createApiKey(label, expiresInDays),
    // Not awaited: the one-time secret must reach the page even while the list refresh hangs.
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) }); },
  });
}

/** Revokes a key by prefix and refreshes the list. */
export function useRevokeApiKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (prefix: string) => revokeApiKey(prefix),
    // The row leaves the cache at once; the refresh is not awaited, as for create.
    onSuccess: (_done, prefix) => {
      queryClient.setQueryData<ApiKey[]>(apiKeyKeys.own(userId), (keys) => keys?.filter((key) => key.prefix !== prefix));
      void queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) });
    },
  });
}
