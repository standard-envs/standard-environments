import { queryOptions, type QueryClient } from "@tanstack/react-query";
import { fetchApiTrial } from "./client";

// PR 988 QA follows the principal's real-app-only instruction: four detail GETs became
// one on the retained ge-x543 run; no automated regression coverage is claimed.
/** Share authorized detail reads while keeping unfinished trials immediately stale; it carries no regrade fields. */
export function trialDetailQuery(trialId: string, devUserId: string) {
  return queryOptions({
    queryKey: ["trial", trialId, devUserId, "detail"] as const,
    queryFn: () => fetchApiTrial(trialId, devUserId),
    staleTime: (query) => query.state.data?.finished_at ? 30_000 : 0,
  });
}

/** The detail with the regrade fields, slow for the run's submitter; keyed under the detail so one refresh covers both. */
export function trialRegradeQuery(trialId: string, devUserId: string) {
  const detail = trialDetailQuery(trialId, devUserId);
  return queryOptions({
    queryKey: [...detail.queryKey, "regrade"] as const,
    queryFn: () => fetchApiTrial(trialId, devUserId, { gradingActions: true }),
    staleTime: (query) => query.state.data?.finished_at ? 30_000 : 0,
  });
}

/** Discard pre-mutation detail reads before refreshing dependent trial panels. */
export async function invalidateTrialDetail(
  queryClient: QueryClient,
  trialId: string,
  devUserId: string,
  scope: "retry" | "all" = "all",
) {
  await queryClient.cancelQueries({ queryKey: trialDetailQuery(trialId, devUserId).queryKey });
  if (scope === "retry") {
    await queryClient.invalidateQueries({ queryKey: trialDetailQuery(trialId, devUserId).queryKey });
    await queryClient.invalidateQueries({ queryKey: ["trial", trialId, "grading-retry", devUserId] });
    return;
  }
  await queryClient.invalidateQueries({ queryKey: ["trial", trialId] });
}
