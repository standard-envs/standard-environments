import { useQuery } from "@tanstack/react-query";

import { fetchRunGroupLineage, fetchRunGroups } from "./run-groups-client";
import { isActiveRunStatus, type RunStatus } from "./runs-client";

const ACTIVE_POLL_INTERVAL_MS = 5_000;
const IDLE_POLL_INTERVAL_MS = 30_000;

export function runGroupsPollingInterval(
  items:
    | readonly {
        readonly progress: {
          readonly queuedCount: number;
          readonly runningCount: number;
        };
      }[]
    | undefined,
) {
  return items?.some(
    (group) =>
      group.progress.queuedCount > 0 || group.progress.runningCount > 0,
  )
    ? ACTIVE_POLL_INTERVAL_MS
    : IDLE_POLL_INTERVAL_MS;
}

export function runGroupLineagePollingInterval(
  items:
    | readonly {
        readonly status: RunStatus;
        readonly isCurrent: boolean;
      }[]
    | undefined,
  enabled: boolean,
) {
  if (!enabled) return false;
  return items?.some(
    (execution) =>
      execution.isCurrent && isActiveRunStatus(execution.status),
  )
    ? ACTIVE_POLL_INTERVAL_MS
    : IDLE_POLL_INTERVAL_MS;
}

export function useRunGroups(
  devUserId: string,
  datasetId: string,
  page: { readonly limit: number; readonly offset: number },
) {
  return useQuery({
    queryKey: ["run-groups", devUserId, datasetId, page.limit, page.offset],
    queryFn: ({ signal }) => fetchRunGroups(devUserId, datasetId, page, signal),
    refetchInterval: (query) =>
      runGroupsPollingInterval(query.state.data?.items),
  });
}

export function useRunGroupLineage(
  devUserId: string,
  groupId: string,
  page: { readonly limit: number; readonly cursor: string | null },
  enabled: boolean,
) {
  return useQuery({
    queryKey: ["run-group-lineage", devUserId, groupId, page.limit, page.cursor],
    queryFn: ({ signal }) =>
      fetchRunGroupLineage(devUserId, groupId, page, signal),
    enabled,
    refetchInterval: (query) =>
      runGroupLineagePollingInterval(query.state.data?.items, enabled),
  });
}
