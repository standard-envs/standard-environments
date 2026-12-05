import { useQuery } from "@tanstack/react-query";

import * as datasetApi from "./dataset-client";

/** One corpus page's query key, shared by every corpus Tasks read. */
export const corpusTasksKey = (devUserId: string, query: datasetApi.CorpusQuery) => [
  "corpus-tasks", devUserId, query.q ?? "", query.domain ?? "", query.category ?? "",
  query.datasetId ?? "", query.offset ?? 0, query.limit ?? 50,
] as const;

/** One corpus page, kept stable while the next page loads. */
export function useCorpusTasks(
  devUserId: string,
  query: datasetApi.CorpusQuery,
  enabled = true,
  staleTime?: number,
) {
  return useQuery({
    queryKey: corpusTasksKey(devUserId, query),
    queryFn: /** Read one corpus task page from REST. */ ({ signal }) =>
      datasetApi.fetchCorpusTaskPage(query, signal),
    enabled,
    ...(staleTime !== undefined ? { staleTime } : {}),
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: /** Retain previous page while loading the next. */ (previous) => previous,
  });
}

