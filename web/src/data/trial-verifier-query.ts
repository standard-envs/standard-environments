import { queryOptions, type QueryClient } from "@tanstack/react-query";

import { isApiTrialId } from "./client";
import { trialRegradeQuery } from "./trial-detail-query";
import { fetchTrialVerifier } from "./trial-stream";

/** Reuse authorized trial metadata across the trial and task inspectors. */
export function trialVerifierQuery(client: QueryClient, trialId: string, userId?: string) {
  return queryOptions({
    queryKey: ["trial", trialId, "verifier", userId] as const,
    /** Resolve shared detail before reading fresh rewards and grading evidence. */
    queryFn: async () => {
      const detail = userId && isApiTrialId(trialId)
        ? await client.fetchQuery(trialRegradeQuery(trialId, userId))
        : undefined;
      return fetchTrialVerifier(trialId, true, detail);
    },
  });
}
