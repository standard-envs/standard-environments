import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { createGatewayKey, fetchGatewayKeys, revokeGatewayKey } from "./gateway-keys-client";

export const gatewayKeyKeys = {
  own: (userId: string) => ["gateway-keys", userId] as const,
};

/** The signed-in user's gateway keys, cached per user. */
export function useGatewayKeys(userId: string) {
  return useQuery({
    queryKey: gatewayKeyKeys.own(userId),
    queryFn: ({ signal }) => fetchGatewayKeys(signal),
  });
}

/** Makes a key and refreshes the list; the caller keeps the one-time text. */
export function useCreateGatewayKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ label, credentialId, expiresInDays }: { label: string; credentialId: string; expiresInDays: number }) =>
      createGatewayKey(label, credentialId, expiresInDays),
    // Not awaited, so the one-time text reaches the page even while a refresh hangs.
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: gatewayKeyKeys.own(userId) });
    },
  });
}

/** Revokes a key by id and refreshes the list. */
export function useRevokeGatewayKey(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (keyId: string) => revokeGatewayKey(keyId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: gatewayKeyKeys.own(userId) });
    },
  });
}
