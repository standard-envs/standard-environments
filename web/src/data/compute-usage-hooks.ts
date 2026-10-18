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

export function useUsageMonths() {
  return useQuery({ queryKey: computeUsageKeys.months, queryFn: ({ signal }) => fetchUsageMonths(signal) });
}

export function useUsageMonth(month: string | null) {
  return useQuery({
    queryKey: computeUsageKeys.month(month ?? ""),
    queryFn: ({ signal }) => fetchUsageMonth(month!, signal),
    enabled: month !== null,
  });
}

export function useUsageUsers(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "users"],
    queryFn: ({ signal }) => fetchUsageUsers(month!, signal),
    enabled: month !== null,
  });
}

export function useUsageAccuracy(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "accuracy"],
    queryFn: ({ signal }) => fetchUsageAccuracy(month!, signal),
    enabled: month !== null,
  });
}

export function useCloudRunDays(month: string | null) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month ?? ""), "cloud-run-days"],
    queryFn: ({ signal }) => fetchCloudRunDays(month!, signal),
    enabled: month !== null,
  });
}

export function useUsageFeatures(month: string, userId: string) {
  return useQuery({
    queryKey: [...computeUsageKeys.month(month), "user", userId, "features"],
    queryFn: ({ signal }) => fetchUsageFeatures(month, userId, signal),
  });
}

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

export function useCloseUsageMonth() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (month: string) => closeUsageMonth(month),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: computeUsageKeys.all }),
  });
}
