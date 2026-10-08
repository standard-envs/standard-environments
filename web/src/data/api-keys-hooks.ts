import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { createApiKey, fetchApiKeys, revokeApiKey } from "./api-keys-client";

export const apiKeyKeys = {
  own: (userId: string) => ["api-keys", userId] as const,
};

export function useApiKeys(userId: string) {
  return useQuery({
    queryKey: apiKeyKeys.own(userId),
    queryFn: ({ signal }) => fetchApiKeys(signal),
  });
}

export function useCreateApiKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ label, expiresInDays }: { label: string; expiresInDays: number | null }) =>
      createApiKey(label, expiresInDays),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) }),
  });
}

export function useRevokeApiKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (prefix: string) => revokeApiKey(prefix),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: apiKeyKeys.own(userId) }),
  });
}
