import type { UseQueryResult } from "@tanstack/react-query";

/** The REST query's status once a replica answer owns the data: no loading or error from
 * REST while rows are shown, and its own status before that. */
export function zeroQueryStatus(
  fromZero: boolean,
  rest: Pick<UseQueryResult, "isPending" | "isLoading" | "isError" | "error">,
  zeroPending = false,
): { isPending: boolean; isLoading: boolean; isError: boolean; error: Error | null } {
  const pending = !fromZero && rest.isPending;
  return {
    isPending: pending,
    isLoading: (zeroPending && rest.isPending) || (!fromZero && rest.isLoading),
    isError: !fromZero && rest.isError,
    error: fromZero ? null : rest.error,
  };
}
