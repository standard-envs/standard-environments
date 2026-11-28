import { hashKey, useQueries, useQuery, useQueryClient, type QueryKey, type UseQueryResult } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { useIdentity } from "@/lib/identity";
import { liveSubject, useLiveReads, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroOwnRunGroupList, useZeroRunGroupList, type ZeroRunGroupRow } from "@/lib/zero-reads";

import {
  fromStoredSummary,
  fetchRunGroup,
  fetchRunGroupCohort,
  fetchRunGroupLaneReadiness,
  fetchRunGroupLineage,
  fetchRunGroupRetryState,
  fetchRunGroups,
  isStoredRowWithheld,
  sourceKey,
  storedNewerVersions,
  type BenchmarkSource,
  type RunGroup,
  type RunGroupLane,
  type RunGroupOperatorRetryState,
  type RunGroupPage,
} from "./run-groups-client";

/** One page of stored rows, with a REST page when Zero cannot serve it or a controller
 *  has a withheld row. REST reads again on the viewer's and active groups' events. */
export function useRunGroups(
  devUserId: string,
  source: BenchmarkSource,
  page: { readonly limit: number; readonly offset: number },
): { readonly data: RunGroupPage; readonly error: Error | null } | { readonly data: undefined; readonly error: Error | null } {
  const query = runGroupsQuery(devUserId, source, page);
  const { capabilities } = useIdentity();
  const rows = useZeroRunGroupList(source, true);
  const stored = useStoredRunGroupPage(rows, page);
  const needsControllerRead = stored?.items.some(
    /** A controller can ask REST to resolve a withheld shared row for this reader. */
    (group) => !group.trialDataVisible && (group.submittedBy === devUserId || capabilities.isAdmin),
  );
  const viaRest = rows !== ZERO_PENDING && (stored === undefined || needsControllerRead === true);
  const groups = useQuery({ ...query, enabled: viaRest });
  const rest = viaRest ? groups.data?.items ?? [] : [];
  // The viewer's own groups start and change under `user_runs`; every listed row keeps
  // its `run_group` subscription while on the page regardless of visibility.
  useLiveSubjects(viaRest ? [
    liveSubject.userRuns(devUserId),
    ...rest.map((group) => liveSubject.runGroup(group.groupId)),
  ] : [], query.queryKey);
  useReadWhenStockoutsLapse(rest, groups.dataUpdatedAt, query.queryKey);
  if (stored !== undefined && (!viaRest || groups.data === undefined)) {
    return { data: stored, error: viaRest ? groups.error : null };
  }
  // While the replica re-syncs, a page REST already filled stays; a cold mount has none yet.
  return { data: groups.data, error: groups.error };
}

/** One page of a source's stored replica rows, in REST's order, with stockouts aged on a clock
 *  that moves once at the soonest mark's expiry; undefined until rows arrive or if one will not parse. */
function useStoredRunGroupPage(
  rows: readonly ZeroRunGroupRow[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  page: { readonly limit: number; readonly offset: number },
): RunGroupPage | undefined {
  const [now, setNow] = useState(() => Date.now());
  const all = useMemo(() => {
    if (!Array.isArray(rows)) return undefined;
    // Review finding (PR 1567, missing summary row): a group's insert asks for its row by trigger and the
    // wake writes it within seconds, the lag the note states; production had 0 groups without a row
    // (383 of 383), so the delivered rows are taken as the list.
    const groups = rows.map((row) => fromStoredSummary(row.summary, now));
    return groups.every((group): group is RunGroup => group !== null) ? groups : undefined;
  }, [rows, now]);
  const soonest = Math.min(...(all ?? []).flatMap(({ stockout }) => stockout?.expiresInSeconds ?? []));
  const deadline = Number.isFinite(soonest) ? now + soonest * 1000 : undefined;
  useEffect(() => {
    if (deadline === undefined) return undefined;
    // One re-derivation at a deadline the row states, never repeated: a mark lapses with no write.
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, deadline - Date.now()));
    return () => clearTimeout(timer);
  }, [deadline]);
  if (!all) return undefined;
  return { items: all.slice(page.offset, page.offset + page.limit), total: all.length, limit: page.limit, offset: page.offset };
}

/** Re-read once when the soonest stockout mark in a read ages out, which no write announces. */
function useReadWhenStockoutsLapse(
  groups: readonly { readonly stockout: { readonly expiresInSeconds?: number } | null }[],
  updatedAt: number,
  queryKey: QueryKey,
): void {
  const client = useQueryClient();
  const seconds = Math.min(...groups.flatMap(({ stockout }) => stockout?.expiresInSeconds ?? []));
  const key = hashKey(queryKey);
  useEffect(() => {
    if (!Number.isFinite(seconds) || !updatedAt) return undefined;
    // Review (#1443): one read at a deadline the server stated, never repeated: the plan's kept
    // exception (the agent picker's listing expiry); an aging-out mark writes nothing to signal.
    // Counted from when the read arrived, so the browser's clock never meets the server's.
    const timer = setTimeout(
      () => void client.invalidateQueries({ queryKey: JSON.parse(key) as QueryKey, exact: true }),
      Math.max(0, updatedAt + seconds * 1000 - Date.now()),
    );
    return () => clearTimeout(timer);
  }, [seconds, updatedAt, key, client]);
}

/** Whether a group still has tasks queued or running: the one rule every run-group view follows. */
export function groupActive(group: { readonly trialDataVisible?: boolean; readonly progress: { readonly queuedCount: number | null; readonly runningCount: number | null } }) {
  return group.trialDataVisible !== false
    && ((group.progress.queuedCount ?? 0) > 0 || (group.progress.runningCount ?? 0) > 0);
}

/** Share the benchmark's current run page without adding a second live owner. */
export function runGroupsQuery(devUserId: string, source: BenchmarkSource, page: { readonly limit: number; readonly offset: number }) {
  return {
    queryKey: ["run-groups", devUserId, sourceKey(source), page.limit, page.offset],
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroups(source, page, signal),
  };
}

/** One run group, re-read whenever it changes while `enabled`. */
export function useRunGroup(
  devUserId: string,
  groupId?: string,
  { enabled = true }: { readonly enabled?: boolean } = {},
) {
  const queryKey = ["run-group", devUserId, groupId];
  useLiveSubjects([liveSubject.runGroup(groupId)], queryKey);
  const group = useQuery({
    queryKey,
    queryFn: ({ signal }) => {
      if (!groupId) throw new Error("run group ID is required");
      return fetchRunGroup(groupId, signal);
    },
    enabled: Boolean(groupId) && enabled,
  });
  useReadWhenStockoutsLapse(group.data ? [group.data] : [], group.dataUpdatedAt, queryKey);
  return group;
}

/** The groups comparable with this one, re-read when this group changes while `enabled`. */
export function useRunGroupCohort(
  devUserId: string,
  groupId: string,
  enabled: boolean,
) {
  const queryKey = ["run-group-cohort", devUserId, groupId];
  useLiveSubjects([enabled && liveSubject.runGroup(groupId)], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchRunGroupCohort(groupId, {}, signal),
    enabled,
    staleTime: 30_000,
  });
}

/** One page of this group's attempt lineage, re-read when the group changes while `enabled`. */
export function useRunGroupLineage(
  devUserId: string,
  groupId: string,
  page: { readonly limit: number; readonly cursor: string | null },
  enabled: boolean,
) {
  const queryKey = ["run-group-lineage", devUserId, groupId, page.limit, page.cursor];
  useLiveSubjects([enabled && liveSubject.runGroup(groupId)], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchRunGroupLineage(groupId, page, signal),
    enabled,
  });
}

/** The query key one run group's retry state is cached under. */
export function runGroupRetryStateKey(devUserId: string, groupId: string) {
  return ["run-group-retry-state", devUserId, groupId];
}

/** One run group's retry-state query: the key and fetcher every reader of it shares. */
export function runGroupRetryStateQuery(devUserId: string, groupId: string) {
  return {
    queryKey: runGroupRetryStateKey(devUserId, groupId),
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroupRetryState(groupId, signal),
  };
}

/** This group's retry state, re-read when its retry state can have changed while `enabled`. */
export function useRunGroupRetryState(
  devUserId: string,
  groupId: string,
  enabled: boolean,
) {
  const query = runGroupRetryStateQuery(devUserId, groupId);
  useLiveSubjects([enabled && liveSubject.runGroupRetry(groupId)], query.queryKey);
  return useQuery({ ...query, enabled });
}

/** Newer task versions for *groupIds*, read from synced rows or owner retry state when
 *  withheld (`trial_data_visible: false`) and woken by `run_group_retry` live events. */
export function useStoredNewerVersions(
  devUserId: string,
  customBenchmarkId: string | null,
  groupIds: readonly string[],
  enabled: boolean,
): ReadonlyMap<string, readonly string[]> {
  const active = enabled && customBenchmarkId !== null && groupIds.length > 0;
  const rows = useZeroOwnRunGroupList(
    { kind: "custom", id: customBenchmarkId ?? "" },
    active,
  );
  const wanted = groupIds.join(",");
  const { stored, withheldIds } = useMemo(() => {
    const mine = new Set(wanted ? wanted.split(",") : []);
    const matched = active && Array.isArray(rows) ? rows.filter((row) => mine.has(row.groupId)) : [];
    return {
      stored: matched,
      withheldIds: matched.filter((row) => isStoredRowWithheld(row.summary)).map((row) => row.groupId),
    };
  }, [active, rows, wanted]);
  const combine = useCallback(
    /** Map withheld group IDs to newer versions, dropping stale data on error. */
    (results: readonly UseQueryResult<RunGroupOperatorRetryState>[]) =>
      new Map(
        withheldIds.map((groupId, index) => {
          const result = results[index];
          return [
            groupId,
            result && !result.isError ? (result.data?.newerVersionTaskIds ?? []) : [],
          ] as const;
        }),
      ),
    [withheldIds],
  );
  // Sparse owner-purged fallback: visible rows make 0 REST calls, and withheld rows stay
  // per-group without a batch endpoint or cap (approved by orchestrator on PR 2952).
  const fallback = useQueries({
    queries: withheldIds.map((groupId) => runGroupRetryStateQuery(devUserId, groupId)),
    combine,
  });
  useLiveReads(
    withheldIds.map((groupId) => ({
      subjects: [liveSubject.runGroupRetry(groupId)],
      queryKey: runGroupRetryStateKey(devUserId, groupId),
    })),
  );
  return useMemo(
    () =>
      new Map(
        stored.map((row) => [
          row.groupId,
          fallback.get(row.groupId) ?? storedNewerVersions(row.summary),
        ]),
      ),
    [stored, fallback],
  );
}

/** Read lane labels on open and refresh readiness for visible pickers. */
export function useExecutionLanes(
  devUserId: string,
  { enabled = true, watchChanges = true }: { enabled?: boolean; watchChanges?: boolean } = {},
) {
  const queryKey = ["run-group-lane-readiness", devUserId] as const;
  useLiveSubjects([enabled && watchChanges && liveSubject.laneReadiness], queryKey);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchRunGroupLaneReadiness(signal),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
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
