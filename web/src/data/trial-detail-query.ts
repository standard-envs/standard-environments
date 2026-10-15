import { queryOptions } from "@tanstack/react-query";
import { fetchApiTrial } from "./client";

/** Share authorized detail reads while keeping unfinished trials immediately stale. */
export function trialDetailQuery(trialId: string, devUserId: string) {
  return queryOptions({
    queryKey: ["trial", trialId, devUserId, "detail"] as const,
    queryFn: () => fetchApiTrial(trialId, devUserId),
    staleTime: (query) => query.state.data?.finished_at ? 30_000 : 0,
  });
}
