import { useQuery, useQueryClient } from "@tanstack/react-query";

import { isKeyAccessRefused, isQueryAccessRefused, isQueryScopeAccessRefused, useQueryScopeAccessRefused, useZeroRevocationGate, useZeroRevocationReset } from "@/lib/zero-revocation-gate";

import * as datasetApi from "./dataset-client";

/** One corpus page's query key, shared by every corpus Tasks read. */
export const corpusTasksKey = (devUserId: string, query: datasetApi.CorpusQuery) => [
  "corpus-tasks", devUserId, query.q ?? "", query.domain ?? "", query.category ?? "",
  query.datasetId ?? "", query.offset ?? 0, query.limit ?? 50, query.includeMemberCounts ?? false,
] as const;

/** One corpus page, kept stable while the next page loads and gated on revocation or access refusal. */
export function useCorpusTasks(
  devUserId: string,
  query: datasetApi.CorpusQuery,
  enabled = true,
  staleTime?: number,
  revokedAt?: number,
) {
  const queryClient = useQueryClient();
  const queryKey = corpusTasksKey(devUserId, query);
  const datasetId = query.datasetId ?? "";
  /** Match every cached page and filter for this viewer's dataset. */
  const matchScope = (candidate: readonly unknown[]) =>
    candidate[0] === "corpus-tasks" &&
    candidate[1] === devUserId &&
    candidate[5] === datasetId;
  const datasetScopeRefused = useQueryScopeAccessRefused(["corpus-tasks-scope", devUserId, datasetId], matchScope, datasetId !== "");
  const scopeRefused = datasetId !== "" && datasetScopeRefused;
  const cachedRefused =
    isKeyAccessRefused(queryClient, queryKey)
    || isQueryAccessRefused(queryClient.getQueryCache().find({ queryKey, exact: true }));
  const resetting = useZeroRevocationReset(queryKey, revokedAt, {
    scopeKey: ["corpus-tasks-scope", devUserId, datasetId] as const,
    match: matchScope,
  });
  const effectiveStaleTime = scopeRefused || cachedRefused ? 0 : staleTime;
  const rest = useQuery({
    queryKey,
    queryFn: /** Read one corpus task page from REST. */ ({ signal }) =>
      datasetApi.fetchCorpusTaskPage(query, signal),
    enabled: enabled && !resetting,
    ...(effectiveStaleTime !== undefined ? { staleTime: effectiveStaleTime } : {}),
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click, unless this scope was refused.
    placeholderData: /** Retain previous page while loading unless the prior query or scope was refused. */ (
      previous,
      previousQuery,
    ) =>
      isQueryAccessRefused(previousQuery) ||
      isQueryScopeAccessRefused(queryClient, { predicate: matchScope })
        ? undefined
        : previous,
  });
  const gate = useZeroRevocationGate({
    queryKey,
    revokedAt,
    resetting,
    enabled,
    rest,
  });
  const revocationGate = { ...gate, maskCachedData: gate.maskCachedData || scopeRefused };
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

