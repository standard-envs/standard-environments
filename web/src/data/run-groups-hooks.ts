import { hashKey, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";

import { useLeaderboardRestEnabled } from "@/lib/first-read-wait";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { isZeroRevoked, useZeroOwnRunGroupList, useZeroRunGroupList, type ZeroRunGroupRow } from "@/lib/zero-reads";
import { isQueryAccessRefused, useZeroRestQuery } from "@/lib/zero-revocation-gate";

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
  const rows = useZeroRunGroupList(source, enabled);
  const stored = useStoredRunGroupPage(rows, page);
  const { groups, gate } = useRestRunGroups(devUserId, source, page, enabled, rows, stored !== undefined);
  // A page REST filled before its gate closed is not shown while it stays closed.
  if (!enabled) return { data: undefined, error: null };
  if (stored !== undefined && !gate.refusalError) return { data: stored, error: null };
  if (gate.maskCachedData) return { data: undefined, error: groups.error ?? (gate.refusalError instanceof Error ? gate.refusalError : null) };
  // While the replica re-syncs, a page REST already filled stays; a cold mount has none yet.
  return { data: groups.data, error: groups.error };
}

/** REST's half of a group list: *page* read while the replica's *rows* do not answer, re-read on the viewer's own
 *  changes and on each listed group still working, and hidden while access is refused or being rechecked.
 *  *staleTime* 0 reads again however recent the cached page is. */
export function useRestRunGroups(
  devUserId: string,
  source: BenchmarkSource,
  page: { readonly limit: number; readonly offset: number },
  enabled: boolean,
  rows: readonly unknown[] | { zeroReadRevokedAt: number } | typeof ZERO_PENDING | undefined,
  answered: boolean,
  staleTime?: number,
) {
  const query = { ...runGroupsQuery(devUserId, source, page), ...(staleTime === undefined ? {} : { staleTime }) };
  const revokedAt = enabled && isZeroRevoked(rows) ? rows.zeroReadRevokedAt : undefined;
  const { rest: groups, gate, viaRest } = useZeroRestQuery(query, {
    enabled, fromZero: answered, fallback: !answered && rows !== ZERO_PENDING, revokedAt,
  });
  const rest = viaRest && !gate.maskCachedData ? groups.data?.items ?? [] : [];
  // The viewer's own groups start and change under `user_runs`; a listed group that is
  // still working changes under its own subject, whoever launched it.
  useLiveSubjects(viaRest ? [
    liveSubject.userRuns(devUserId),
    ...rest.filter(groupActive).map((group) => liveSubject.runGroup(group.groupId)),
  ] : [], query.queryKey);
  useReadWhenStockoutsLapse(rest, groups.dataUpdatedAt, query.queryKey);
  return { groups, gate, viaRest };
}

/** `useRunGroups`' page with the viewer's own withheld rows drawn from one API read of just those, re-read
 *  when one of them changes: the stored row is one for every reader, and only the API recalculates it. */
export function useViewerRunGroups(
  devUserId: string,
  source: BenchmarkSource,
  page: { readonly limit: number; readonly offset: number },
): ReturnType<typeof useRunGroups> {
  const { data, error } = useRunGroups(devUserId, source, page);
  // Only a stored row carries `summaryFacts`; one REST answered is the viewer's own read already.
  const groupIds = (data?.items ?? [])
    .filter((group) => group.summaryFacts && !group.trialDataVisible && group.submittedBy === devUserId)
    .map((group) => group.groupId);
  const query = ownRunGroupsQuery(devUserId, source, page.limit, groupIds);
  const subjects = groupIds.map(liveSubject.runGroup).filter((subject): subject is string => subject !== null);
  const ownKey = hashKey(query.queryKey);
  // The usual catch-up stays: a withheld row never says whether anything is still running.
  useLiveSubjects(subjects, query.queryKey);
  const ownEnabled = useLeaderboardRestEnabled({
    key: ownKey,
    scope: ownKey,
    subject: subjects.length > 0 ? subjects : null,
    enabled: groupIds.length > 0,
    eligible: true,
    hasRow: false,
  });
  const own = useQuery({
    ...query,
    enabled: ownEnabled,
    placeholderData: /** Keep the rows already read while another joins them, unless that read was refused. */ (previous, previousQuery) =>
      isQueryAccessRefused(previousQuery) ? undefined : previous,
  });
  const mine = new Map((own.data?.items ?? [])
    .filter((group) => group.trialDataVisible && group.submittedBy === devUserId)
    .map((group) => [group.groupId, group]));
  // Review finding (a failed own read puts an error over a list that rendered) shown invalid: without it the dash would tell
  // the submitter their own row is withheld. Review finding (a refused read keeps its old rows) shown invalid: the app's query
  // cache drops a run group read's rows on 403 and 404 (`dropRefusedRows`).
  if (!data) return { data, error };
  const items = data.items.map((group) => (group.trialDataVisible ? group : mine.get(group.groupId) ?? group));
  return { data: { ...data, items }, error: error ?? own.error };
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

/** The viewer's own withheld groups by id, which only the API calculates for them. */
export function ownRunGroupsQuery(devUserId: string, source: BenchmarkSource, limit: number, groupIds: readonly string[]) {
  return {
    queryKey: ["run-groups", devUserId, sourceKey(source), "own", ...groupIds],
    queryFn: ({ signal }: { signal: AbortSignal }) => fetchRunGroups(source, { limit, groupIds }, signal),
  };
}

/** Cache scope of an expanded group's detail. */
export const runGroupKey = (viewer: string, groupId?: string) =>
  ["run-group", viewer, groupId] as const;

/** Re-read the group when it changes, optionally skipping the initial stream catch-up. */
export function useRunGroup(devUserId: string, groupId?: string, catchUp = true) {
  const queryKey = runGroupKey(devUserId, groupId);
  useLiveSubjects([liveSubject.runGroup(groupId)], queryKey, catchUp);
  const group = useQuery({
    queryKey,
    queryFn: ({ signal }) => {
      if (!groupId) throw new Error("run group ID is required");
      return fetchRunGroup(groupId, signal);
    },
    enabled: Boolean(groupId),
  });
  useReadWhenStockoutsLapse(group.data ? [group.data] : [], group.dataUpdatedAt, queryKey);
  return group;
}

/** The groups comparable with this one, re-read when this group changes while `enabled`. */
export function useRunGroupCohort(
  devUserId: string,
  groupId: string,
  enabled: boolean,
  catchUp = true,
) {
  const queryKey = ["run-group-cohort", devUserId, groupId];
  useLiveSubjects([enabled && liveSubject.runGroup(groupId)], queryKey, catchUp);
  return useQuery({
    queryKey,
    queryFn: ({ signal }) =>
      fetchRunGroupCohort(groupId, {}, signal),
    enabled,
    staleTime: 30_000,
  });
}

/** The cache scope for the attempt page displayed by a group. */
export const runGroupLineageKey = (viewer: string, groupId: string, limit: number, cursor: string | null) =>
  ["run-group-lineage", viewer, groupId, limit, cursor] as const;

/** One page of this group's attempt lineage, re-read when the group changes while `enabled`. */
export function useRunGroupLineage(
  devUserId: string,
  groupId: string,
  page: { readonly limit: number; readonly cursor: string | null },
  enabled: boolean,
  catchUp = true,
) {
  const queryKey = runGroupLineageKey(devUserId, groupId, page.limit, page.cursor);
  useLiveSubjects([enabled && liveSubject.runGroup(groupId)], queryKey, catchUp);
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
  catchUp = true,
) {
  const query = runGroupRetryStateQuery(devUserId, groupId);
  useLiveSubjects([enabled && liveSubject.runGroupRetry(groupId)], query.queryKey, catchUp);
  return useQuery({ ...query, enabled });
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
