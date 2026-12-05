import { useQuery } from "@tanstack/react-query";

import { isQueryAccessRefused, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import * as datasetApi from "./dataset-client";

/** One corpus page's query key, shared by every corpus Tasks read. */
export const corpusTasksKey = (devUserId: string, query: datasetApi.CorpusQuery) => [
  "corpus-tasks", devUserId, query.q ?? "", query.domain ?? "", query.category ?? "",
  query.datasetId ?? "", query.offset ?? 0, query.limit ?? 50,
] as const;

/** One corpus page, kept stable while the next page loads and gated on revocation or access refusal. */
export function useCorpusTasks(
  devUserId: string,
  query: datasetApi.CorpusQuery,
  enabled = true,
  staleTime?: number,
  revokedAt?: number,
) {
  const queryKey = corpusTasksKey(devUserId, query);
  const datasetId = query.datasetId ?? "";
  const resetting = useZeroRevocationReset(queryKey, revokedAt, {
    scopeKey: ["corpus-tasks-scope", devUserId, datasetId] as const,
    match: /** Match every cached page and filter for this viewer's dataset. */ (candidate) =>
      candidate[0] === "corpus-tasks" &&
      candidate[1] === devUserId &&
      candidate[5] === datasetId,
  });
  const rest = useQuery({
    queryKey,
    queryFn: /** Read one corpus task page from REST. */ ({ signal }) =>
      datasetApi.fetchCorpusTaskPage(query, signal),
    enabled: enabled && !resetting,
    ...(staleTime !== undefined ? { staleTime } : {}),
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click, unless the prior page was refused.
    placeholderData: /** Retain previous page while loading the next unless the prior query was refused. */ (
      previous,
      previousQuery,
    ) => (isQueryAccessRefused(previousQuery) ? undefined : previous),
  });
  const revocationGate = useZeroRevocationGate({
    queryKey,
    revokedAt,
    resetting,
    enabled,
    rest,
  });
  if (revocationGate.awaitingFreshRest) {
    return {
      ...rest,
      data: undefined,
      error: null,
      isPending: true,
      isPlaceholderData: false,
      revocationGate,
    };
  }
  if (revocationGate.maskCachedData) {
    return {
      ...rest,
      data: undefined,
      isPlaceholderData: false,
      revocationGate,
    };
  }
  return { ...rest, revocationGate };
}

