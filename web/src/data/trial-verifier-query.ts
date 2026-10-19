import { queryOptions, type QueryClient } from "@tanstack/react-query";

import { isApiTrialId } from "./client";
import { trialDetailQuery } from "./trial-detail-query";
import { fetchTrialVerifier } from "./trial-stream";

/** Reuse authorized trial metadata across the trial and task inspectors. */
export function trialVerifierQuery(client: QueryClient, trialId: string, userId?: string) {
  return queryOptions({
    queryKey: ["trial", trialId, "verifier", userId] as const,
    queryFn: async () => {
      const detail = userId && isApiTrialId(trialId)
        ? await client.fetchQuery(trialDetailQuery(trialId, userId))
        : undefined;
      return fetchTrialVerifier(trialId, true, detail);
    },
  });
}
