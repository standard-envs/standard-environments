import { useQuery, type UseQueryOptions, type UseQueryResult } from "@tanstack/react-query";

/** A refused or missing benchmark can no longer show its cached answer. */
export function accessFailure(error: unknown): boolean {
  return !!error && typeof error === "object" && "status" in error && [401, 403, 404].includes(Number(error.status));
}

/** A benchmark read refetches on window focus unless its caller opts out. */
export function useBenchmarkQuery<T>(options: UseQueryOptions<T, Error, T, readonly unknown[]>): UseQueryResult<T, Error> {
  return useQuery({ refetchOnWindowFocus: true, ...options });
}
