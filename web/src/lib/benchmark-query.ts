import { useQuery, type UseQueryOptions, type UseQueryResult } from "@tanstack/react-query";

/** In-memory benchmark reads use the app's ordinary query client. */
export { accessFailure } from "./benchmark-session";

/** A benchmark read refetches on window focus unless its caller opts out, as the retired cache wrapper did. */
export function useBenchmarkQuery<T>(options: UseQueryOptions<T, Error, T, readonly unknown[]>): UseQueryResult<T, Error> {
  return useQuery({ refetchOnWindowFocus: true, ...options });
}
