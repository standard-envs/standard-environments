import { useQuery, type UseQueryOptions, type UseQueryResult } from "@tanstack/react-query";

/** A refused or missing benchmark can no longer show its cached answer. */
export function accessFailure(error: unknown): boolean {
  return !!error && typeof error === "object" && "status" in error && [401, 403, 404].includes(Number(error.status));
}

/** Whether an error is the stand-in a purge leaves (`BenchmarkSession`), which no server answered. */
export function isPurged(error: unknown): boolean {
  return !!(error as { purged?: boolean } | null)?.purged;
}

/** An access failure of this read, not the 401 stand-in every benchmark read gets when another is refused. */
export function ownAccessFailure(error: unknown): boolean {
  return accessFailure(error) && !(isPurged(error) && Number((error as { status: unknown }).status) === 401);
}

/** A benchmark read refetches on window focus unless its caller opts out. */
export function useBenchmarkQuery<T>(options: UseQueryOptions<T, Error, T, readonly unknown[]>): UseQueryResult<T, Error> {
  return useQuery({ refetchOnWindowFocus: true, ...options });
}
