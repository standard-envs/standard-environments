import { hashKey, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { afterCurrentQueryReads, liveSubject, useLiveSubjects } from "@/lib/live-events";
import { refusedAccess } from "@/lib/query-client";
import { retryableStatus } from "@/lib/stream-backoff";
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
  sourceKey,
  storedNewerVersions,
  type BenchmarkSource,
  type RunGroup,
  type RunGroupLane,
  type RunGroupPage,
} from "./run-groups-client";

/** One page of a source's run groups: the replica's stored rows paged here once they arrive, else REST
 *  re-read on the viewer's own changes and on each listed group still working; nothing while not `enabled`. */
export function useRunGroups(
  devUserId: string,
  source: BenchmarkSource,
  page: { readonly limit: number; readonly offset: number },
  enabled = true,
): { readonly data: RunGroupPage; readonly error: Error | null } | { readonly data: undefined; readonly error: Error | null } {
  const query = runGroupsQuery(devUserId, source, page);
  const rows = useZeroRunGroupList(source, enabled);
  const stored = useStoredRunGroupPage(rows, page);
  // REST answers only when the replica will not: a connected one still answering is waited for.
  const viaRest = enabled && stored === undefined && rows !== ZERO_PENDING;
  const groups = useQuery({ ...query, enabled: viaRest });
  const rest = viaRest ? groups.data?.items ?? [] : [];
  // The viewer's own groups start and change under `user_runs`; a listed group that is
  // still working changes under its own subject, whoever launched it.
  useLiveSubjects(viaRest ? [
    liveSubject.userRuns(devUserId),
    ...rest.filter(groupActive).map((group) => liveSubject.runGroup(group.groupId)),
  ] : [], query.queryKey);
  useReadWhenStockoutsLapse(rest, groups.dataUpdatedAt, query.queryKey);
  // A page REST filled before its gate closed is not shown while it stays closed.
  if (!enabled) return { data: undefined, error: null };
  if (stored !== undefined) return { data: stored, error: null };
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

/** Whether a failed read can still recover via LiveEvents's heartbeat or tab-shown retry. */
function retryableReadError(error: unknown): boolean {
  if (!error || refusedAccess(error)) return false;
  const { status } = error as { status?: unknown };
  return typeof status !== "number" || status < 400 || status >= 500 || retryableStatus(status);
}

/** One run group, re-read whenever it changes while `watch` or failure recovery needs SSE. */
export function useRunGroup(devUserId: string, groupId?: string, watch = true) {
  const queryKey = ["run-group", devUserId, groupId];
  const group = useQuery({
    queryKey,
    queryFn: ({ signal }) => {
      if (!groupId) throw new Error("run group ID is required");
      return fetchRunGroup(groupId, signal);
    },
    enabled: Boolean(groupId),
  });
  const recover = retryableReadError(group.error);
  useLiveSubjects([(watch || recover) && liveSubject.runGroup(groupId)], queryKey);
  useReadWhenStockoutsLapse(group.data ? [group.data] : [], group.dataUpdatedAt, queryKey);
  return group;
}

/** The groups comparable with this one, re-read when this group changes while `enabled` and `watch` or recovering. */
export function useRunGroupCohort(
  devUserId: string,
  groupId: string,
  enabled: boolean,
  watch = true,
) {
  const queryKey = ["run-group-cohort", devUserId, groupId];
  const cohort = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchRunGroupCohort(groupId, {}, signal),
    enabled,
    staleTime: 30_000,
  });
  const recover = retryableReadError(cohort.error);
  useLiveSubjects([enabled && (watch || recover) && liveSubject.runGroup(groupId)], queryKey);
  return cohort;
}

/** One page of this group's attempt lineage, re-read when the group changes while `enabled` and `watch` or recovering. */
export function useRunGroupLineage(
  devUserId: string,
  groupId: string,
  page: { readonly limit: number; readonly cursor: string | null },
  enabled: boolean,
  watch = true,
) {
  const queryKey = ["run-group-lineage", devUserId, groupId, page.limit, page.cursor];
  const lineage = useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchRunGroupLineage(groupId, page, signal),
    enabled,
  });
  const recover = retryableReadError(lineage.error);
  useLiveSubjects([enabled && (watch || recover) && liveSubject.runGroup(groupId)], queryKey);
  return lineage;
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

/** This group's retry state, re-read when its retry state can have changed while `enabled` and `watch` or recovering. */
export function useRunGroupRetryState(
  devUserId: string,
  groupId: string,
  enabled: boolean,
  watch = true,
) {
  const query = runGroupRetryStateQuery(devUserId, groupId);
  const retryState = useQuery({ ...query, enabled });
  const recover = retryableReadError(retryState.error);
  useLiveSubjects([enabled && (watch || recover) && liveSubject.runGroupRetry(groupId)], query.queryKey);
  return retryState;
}

/** Wait for in-flight reads of *queryKey* before invalidating with *refetchType*. */
export async function invalidateAfterCurrentReads(
  client: ReturnType<typeof useQueryClient>,
  queryKey: QueryKey,
  refetchType: "active" | "none",
  exact = false,
): Promise<void> {
  if (refetchType === "none") {
    await client.invalidateQueries({ queryKey, exact, refetchType });
    return;
  }
  await afterCurrentQueryReads(
    client,
    { queryKey, exact },
    () => client.invalidateQueries({ queryKey, exact, refetchType }),
  );
}

/** The newer task versions each of a custom benchmark's *groupIds* stores in its synced row;
 *  empty while the replica has not delivered them, and read only while `enabled`. */
export function useStoredNewerVersions(
  customBenchmarkId: string | null,
  groupIds: readonly string[],
  enabled: boolean,
): ReadonlyMap<string, readonly string[]> {
  // Review finding shown invalid (no REST fallback): the banner reads synced rows, so it is
  // absent until the replica delivers them; pressing the button fetches fresh retry state
  // (okf/architectures/campaigns.md).
  const rows = useZeroOwnRunGroupList(
    { kind: "custom", id: customBenchmarkId ?? "" },
    enabled && customBenchmarkId !== null && groupIds.length > 0,
  );
  const wanted = groupIds.join(",");
  return useMemo(() => {
    const mine = new Set(wanted.split(","));
    const stored = Array.isArray(rows) ? rows.filter((row) => mine.has(row.groupId)) : [];
    return new Map(stored.map((row) => [row.groupId, storedNewerVersions(row.summary)]));
  }, [rows, wanted]);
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
