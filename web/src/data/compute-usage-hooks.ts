import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  type AttemptSort,
  closeUsageMonth,
  fetchCloudRunDays,
  fetchUsageAccuracy,
  fetchUsageAttempts,
  fetchUsageFeatures,
  fetchUsageMonth,
  fetchUsageMonths,
  fetchUsageUsers,
} from "./compute-usage-client";

export const computeUsageKeys = {
  all: ["compute-usage"] as const,
  months: ["compute-usage", "months"] as const,
  month: (month: string) => ["compute-usage", "month", month] as const,
};

/** The months with recorded compute. */
export function useUsageMonths() {
  return useQuery({ queryKey: computeUsageKeys.months, queryFn: ({ signal }) => fetchUsageMonths(signal) });
}

/** One month's books. */
export function useUsageMonth(month: string | null) {
  return useQuery({
    queryKey: computeUsageKeys.month(month ?? ""),
    queryFn: ({ signal }) => fetchUsageMonth(month!, signal),
    enabled: month !== null,
  });
}

/** The people for a month. */
export function useUsageUsers(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "users"],
    queryFn: ({ signal }) => fetchUsageUsers(month!, signal),
    enabled: month !== null,
  });
}

/** Per-lane accuracy for a month. */
export function useUsageAccuracy(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "accuracy"],
    queryFn: ({ signal }) => fetchUsageAccuracy(month!, signal),
    enabled: month !== null,
  });
}

/** Cloud Run by day for a month. */
export function useCloudRunDays(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "cloud-run-days"],
    queryFn: ({ signal }) => fetchCloudRunDays(month!, signal),
    enabled: month !== null,
  });
}

/** One person's features for a month. */
export function useUsageFeatures(month: string, userId: string) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month), "user", userId, "features"],
    queryFn: ({ signal }) => fetchUsageFeatures(month, userId, signal),
  });
}

/** One page of a person's attempts. */
export function useUsageAttempts(query: {
  month: string;
  userId: string;
  feature: string | null;
  sort: AttemptSort;
  page: number;
}) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(query.month), "user", query.userId, "attempts", query],
    queryFn: ({ signal }) => fetchUsageAttempts(query, signal),
    placeholderData: keepPreviousData,
  });
}

/** Close a month, then refetch every compute usage query. */
export function useCloseUsageMonth() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (month: string) => closeUsageMonth(month),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: computeUsageKeys.all }),
  });
}
