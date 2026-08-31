import { useQuery } from "@tanstack/react-query";

import { fetchRunGroups } from "./run-groups-client";

export function useRunGroups(
  devUserId: string,
  datasetId: string,
  page: { readonly limit: number; readonly offset: number },
) {
  return useQuery({
    queryKey: ["run-groups", devUserId, datasetId, page.limit, page.offset],
    queryFn: ({ signal }) => fetchRunGroups(devUserId, datasetId, page, signal),
    refetchInterval: (query) =>
      query.state.data?.items.some(
        (group) =>
          group.progress.queuedCount > 0 || group.progress.runningCount > 0,
      )
        ? 5_000
        : false,
  });
}
