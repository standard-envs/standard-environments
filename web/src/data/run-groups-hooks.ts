import { useQuery } from "@tanstack/react-query";

import {
  fetchRunGroup,
  fetchRunGroupCohort,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroupRetryState,
  fetchRunGroups,
  sourceKey,
  type BenchmarkSource,
  type RunGroupLane,
} from "./run-groups-client";
import { isActiveRunStatus, type RunStatus } from "./runs-client";

const ACTIVE_POLL_INTERVAL_MS = 5_000;
const IDLE_POLL_INTERVAL_MS = 30_000;

/** The list's refresh cadence: active while any group can advance; a paused queue cannot. */
export function runGroupsPollingInterval(
  items:
    | readonly {
        readonly pausedAt?: string | null;
        readonly progress: {
          readonly queuedCount: number;
          readonly runningCount: number;
        };
      }[]
    | undefined,
) {
  return items?.some(
    (group) =>
      (!group.pausedAt && group.progress.queuedCount > 0) ||
      group.progress.runningCount > 0,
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
  held = false,
) {
  if (!enabled) return false;
  // A held group's pending executions cannot advance until it is resumed.
  return !held &&
    items?.some(
      (execution) =>
        execution.isCurrent && isActiveRunStatus(execution.status),
    )
    ? ACTIVE_POLL_INTERVAL_MS
    : IDLE_POLL_INTERVAL_MS;
}

export function runGroupRetryStatePollingInterval(
  state:
    | { readonly activeCount: number; readonly pendingCount: number }
    | undefined,
  enabled: boolean,
  held = false,
) {
  if (!enabled || held) return false;
  return state && (state.activeCount > 0 || state.pendingCount > 0)
    ? ACTIVE_POLL_INTERVAL_MS
    : false;
}

export function useRunGroups(
  devUserId: string,
  source: BenchmarkSource,
  page: { readonly limit: number; readonly offset: number },
) {
  return useQuery({
    ...runGroupsQuery(devUserId, source, page),
    refetchInterval: (query) =>
      runGroupsPollingInterval(query.state.data?.items),
  });
}

/** Share the benchmark's current run page without adding a second polling owner. */
export function runGroupsQuery(devUserId: string, source: BenchmarkSource, page: { readonly limit: number; readonly offset: number }) {
  return {
    queryKey: ["run-groups", devUserId, sourceKey(source), page.limit, page.offset],
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroups(source, page, signal),
  };
}

export function useRunGroup(devUserId: string, groupId?: string) {
  return useQuery({
    queryKey: ["run-group", devUserId, groupId],
    queryFn: ({ signal }) => {
      if (!groupId) throw new Error("run group ID is required");
      return fetchRunGroup(groupId, signal);
    },
    enabled: Boolean(groupId),
    // The list's cadence rule, so a paused group's queue is held here too.
    refetchInterval: (query) =>
      runGroupsPollingInterval(query.state.data ? [query.state.data] : undefined),
  });
}

export function useRunGroupCohort(
  devUserId: string,
  groupId: string,
  enabled: boolean,
) {
  return useQuery({
    queryKey: ["run-group-cohort", devUserId, groupId],
    queryFn: ({ signal }) =>
      fetchRunGroupCohort(groupId, {}, signal),
    enabled,
    staleTime: 30_000,
    refetchInterval: enabled ? IDLE_POLL_INTERVAL_MS : false,
  });
}

export function useRunGroupLineage(
  devUserId: string,
  groupId: string,
  page: { readonly limit: number; readonly cursor: string | null },
  enabled: boolean,
  held = false,
) {
  return useQuery({
    queryKey: ["run-group-lineage", devUserId, groupId, page.limit, page.cursor],
    queryFn: ({ signal }) =>
      fetchRunGroupLineage(groupId, page, signal),
    enabled,
    refetchInterval: (query) =>
      runGroupLineagePollingInterval(query.state.data?.items, enabled, held),
  });
}

export function useRunGroupRetryState(
  devUserId: string,
  groupId: string,
  enabled: boolean,
  held = false,
) {
  return useQuery({
    queryKey: ["run-group-retry-state", devUserId, groupId],
    queryFn: ({ signal }) => fetchRunGroupRetryState(groupId, signal),
    enabled,
    refetchInterval: (query) =>
      runGroupRetryStatePollingInterval(query.state.data, enabled, held),
  });
}

/** The server's execution-lane registry with live readiness (one query per user). */
export function useExecutionLanes(devUserId: string, enabled = true) {
  return useQuery({
    queryKey: ["run-group-lane-readiness", devUserId],
    queryFn: ({ signal }) => fetchRunGroupLaneReadiness(signal),
    refetchInterval: 5_000,
    enabled,
  });
}

/** A lane's display name, or the raw provider for one the registry no longer lists. */
export function laneLabel(
  lanes: readonly Pick<RunGroupLane, "provider" | "label">[] | undefined,
  provider: string,
): string {
  return lanes?.find((lane) => lane.provider === provider)?.label ?? provider;
}
