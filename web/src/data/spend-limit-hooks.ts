import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { fetchSpendLimit, writeSpendLimit, type SpendLimit } from "./spend-limit-client";

export const spendLimitKeys = {
  own: (userId: string) => ["spend-limit", userId] as const,
};

export function useSpendLimit(userId: string) {
  return useQuery({
    queryKey: spendLimitKeys.own(userId),
    queryFn: ({ signal }) => fetchSpendLimit(signal),
  });
}

export function useWriteSpendLimit(userId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (maxSpendPerRunUsd: number | null) => writeSpendLimit(maxSpendPerRunUsd),
    onSuccess: (limit: SpendLimit) => {
      queryClient.setQueryData(spendLimitKeys.own(userId), limit);
    },
  });
}
