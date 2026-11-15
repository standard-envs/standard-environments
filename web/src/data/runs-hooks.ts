/**
 * TanStack Query over `runs-client.ts`.
 *
 * A file of its own rather than an append to `hooks.ts`, following
 * `dataset-pipeline-hooks.ts`: the runs surface is a page, not a module, so
 * nothing here belongs in the host's resource envelopes, and keeping it apart
 * means the streaming lane and this one do not edit the same file.
 */

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useMemo, useState } from "react";

import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroActiveRuns, useZeroConnected, useZeroJobs, useZeroRunList, useZeroRunsByIds, type ZeroRunCursor, type ZeroRunRow } from "@/lib/zero-reads";

import { cancelRun, retryAgentRun } from "./client";
import {
  fetchActiveRuns,
  fetchRunCount,
  fetchTaskRunBatch,
  fetchRuns,
  fetchViewerReads,
  isActiveRunStatus,
  RUN_PAGE_SIZE,
  runFromZeroRow,
  runActiveZeroArgs,
  runListZeroArgs,
  runStatusSchema,
  zeroRunCursor,
  type Run,
  type RunPage,
  type RunQuery,
  type RunTrialSummary,
  type ViewerReads,
} from "./runs-client";
import { createRunTrialSummaryLoader } from "./run-trial-summary-loader";
import { queryKeys } from "./hooks";
import { humanReviewKeys } from "./human-reviews-client";

const trialSummaryLoaders = new WeakMap<QueryClient, ReturnType<typeof createRunTrialSummaryLoader>>();

export const runKeys = {
  list: (devUserId: string, query: RunQuery) =>
    ["runs", "list", devUserId, query] as const,
  active: (devUserId: string, query: RunQuery) =>
    ["runs", "active", devUserId, query] as const,
  count: (devUserId: string, filters: RunQuery, windowKey: string) =>
    ["runs", "count", devUserId, filters, windowKey] as const,
  viewerReads: (devUserId: string, windowKey: string) =>
    ["runs", "viewer-reads", devUserId, windowKey] as const,
  taskBatch: (devUserId: string, taskIds: readonly string[], limit: number) =>
    ["runs", "task-batch", devUserId, taskIds, limit] as const,
  trialSummary: (userId: string, trialId: string) => ["runs", "trial-summary", userId, trialId] as const,
  trialSummaries: (userId: string, trialIds: readonly string[]) => ["runs", "trial-summaries", userId, trialIds] as const,
};

/** Refetch every read that counts saved decisions: run lists, task trial lists, trial pages.
 *  Each call names its key prefix; a predicate-only invalidation purges the benchmark cache. */
export function invalidatePreferenceReads(client: QueryClient): Promise<void> {
  const runs = runKeys.list("", {})[0];
  // Trial summaries cache a run's evidence, which counts no decision.
  const summaries = new Set<unknown>([runKeys.trialSummary("", "")[1], runKeys.trialSummaries("", [])[1]]);
  const [taskRoot, , , taskRuns] = queryKeys.taskRuns("", "");
  return Promise.all([
    client.invalidateQueries({ queryKey: [runs], predicate: ({ queryKey }) => !summaries.has(queryKey[1]) }),
    client.invalidateQueries({ queryKey: humanReviewKeys.trial("", "").slice(0, 1) }),
    client.invalidateQueries({ queryKey: [taskRoot], predicate: ({ queryKey }) => queryKey[3] === taskRuns }),
  ]).then(() => undefined);
}

/** Cache completed details by viewer and share serial bounded reads across mounted tables. */
export function useRunTrialSummaries(userId: string, trialIds: readonly string[]) {
  const client = useQueryClient();
  let load = trialSummaryLoaders.get(client);
  if (!load) {
    load = createRunTrialSummaryLoader();
    trialSummaryLoaders.set(client, load);
  }
  const queryKey = runKeys.trialSummaries(userId, trialIds);
  /** Reuse resolved details, including explicit unavailable results, when groups change. */
  function cached() {
    const summaries: Record<string, RunTrialSummary | null> = {};
    for (const id of trialIds) {
      const value = client.getQueryData<RunTrialSummary | null>(runKeys.trialSummary(userId, id));
      if (value !== undefined) summaries[id] = value;
    }
    return summaries;
  }
  const query = useQuery({
    queryKey, enabled: trialIds.length > 0, initialData: cached, staleTime: 0, retry: false,
    queryFn: async ({ signal }) => {
      const summaries = cached();
      const missing = trialIds.filter((id) => !(id in summaries));
      for (let offset = 0; offset < missing.length; offset += 100) {
        signal.throwIfAborted();
        const chunk = missing.slice(offset, offset + 100);
        const response = await load(userId, chunk, signal);
        for (const id of chunk) {
          summaries[id] = response[id] ?? null;
          client.setQueryData(runKeys.trialSummary(userId, id), summaries[id]);
        }
        client.setQueryData(queryKey, { ...summaries });
      }
      return summaries;
    },
  });
  return { summaries: query.data, error: query.error, retry: query.refetch };
}

/** A run in flight moves; the surface that shows it waits on its job to change. */
// Review note: the set changes, and the stream reopens with one authorization read, only
// when a run enters or leaves the active list, which re-reads that list anyway. Run rows
// carry no submitter, so the viewer's own jobs cannot be dropped in favour of `user_runs:`.
function activeJobSubjects(page: RunPage | null | undefined, staged: (jobId: string) => boolean = () => false): (string | null)[] {
  // A run the replica carries waits only on its stage; any other also hears the stored row's
  // write, the read after the job's own write that brings its new values.
  return (page?.items ?? []).filter((run) => isActiveRunStatus(run.status))
    .flatMap((run) => (staged(run.jobId) ? [liveSubject.jobStage(run.jobId)] : [liveSubject.job(run.jobId), liveSubject.jobStage(run.jobId)]));
}

/** A page with each listed active run's replica status laid over its REST row, and which runs the replica
 *  carries; a moved status drops the row's stage, which stays REST's, until the next read brings it. */
function useReplicatedStatus(page: RunPage | null | undefined): { data: RunPage | null | undefined; staged: (jobId: string) => boolean } {
  const connected = useZeroConnected();
  const rows = useZeroJobs((page?.items ?? []).map((run) => run.jobId), Boolean(page?.items.length));
  const delivered = Array.isArray(rows) ? rows : undefined;
  const covered = new Set(delivered?.map((row) => row.jobId));
  // Connected and still delivering counts as carried, so the stream does not reopen when rows land.
  const staged = (jobId: string) => connected && (rows === undefined || covered.has(jobId));
  if (!page || !delivered) return { data: page, staged };
  const live = new Map(delivered.flatMap((row) => {
    const status = runStatusSchema.safeParse(row.status);
    return status.success ? [[row.jobId, { status: status.data, startedAt: row.startedAt }] as const] : [];
  }));
  // A settled REST row stays settled: a replica behind the read cannot move it back.
  const items = page.items.map((run) => {
    const replica = live.get(run.jobId);
    if (!replica || replica.status === run.status || !isActiveRunStatus(run.status)) return run;
    // A start moves the start time with the status, and Zero carries both, so it costs no read.
    const started = run.startedAt == null && replica.startedAt != null ? { startedAt: new Date(replica.startedAt).toISOString() } : {};
    return { ...run, status: replica.status, ...started, stage: null };
  });
  return { data: { ...page, items }, staged };
}

/** The subjects that say a list changed: a run moving adds a row to a list filtered to an active
 *  status and reorders one sorted by status, so that list also hears `user:`, before the stored row moves. */
function runListSubjects(devUserId: string, query: RunQuery) {
  const moves = query.sort === "status" || [query.status ?? []].flat().some(isActiveRunStatus);
  return moves ? [liveSubject.user(devUserId), liveSubject.userRuns(devUserId)] : [liveSubject.userRuns(devUserId)];
}

/** The runs a stored row set holds as REST lists them; undefined where a row the web code cannot parse leaves the page to REST. */
function runsOfRows(rows: readonly ZeroRunRow[]): Run[] | undefined {
  try {
    return rows.map(runFromZeroRow);
  } catch {
    return undefined;
  }
}

/** A replica window as a page: the first 50 rows, `next` the 50th row's cursor when a 51st row shows another page,
 *  and the offset of the rows held while the next window's first answer loads. */
function useRunWindow(answer: ReturnType<typeof useZeroRunList>, offset: number): RunPage | undefined {
  const rows = Array.isArray(answer) ? (answer as readonly ZeroRunRow[]) : undefined;
  const [shown, setShown] = useState<{ rows: readonly ZeroRunRow[]; offset: number }>();
  // New rows are the ones the requested offset asks for; held rows keep the offset they arrived at.
  if (rows && shown?.rows !== rows) setShown({ rows, offset });
  const shownOffset = rows && shown?.rows === rows ? shown.offset : offset;
  return useMemo(() => {
    const items = rows && runsOfRows(rows.slice(0, RUN_PAGE_SIZE));
    if (!rows || !items) return undefined;
    const next = rows.length > RUN_PAGE_SIZE ? zeroRunCursor(rows[RUN_PAGE_SIZE - 1]!) : undefined;
    return { items, total: shownOffset + items.length, limit: RUN_PAGE_SIZE, offset: shownOffset, ...(next ? { next } : {}) };
  }, [rows, shownOffset]);
}

/** How many runs a list's filters match, read apart from its window. It reads again when the window's ids or the viewer's
 *  runs change, and keeps the last count of the same filters until the new one answers. */
function useRunCount(devUserId: string, query: RunQuery, windowKey: string, enabled: boolean): number | undefined {
  const filters: RunQuery = { ...query, sort: undefined, order: undefined, limit: undefined, offset: undefined };
  const queryKey = runKeys.count(devUserId, filters, windowKey);
  const count = useQuery({
    queryKey,
    queryFn: async ({ signal }) => (await fetchRunCount(filters, signal)) ?? null,
    // A count for other filters is not a placeholder: it would label a different list than the rows.
    placeholderData: (previous, previousQuery) => (JSON.stringify(previousQuery?.queryKey[3]) === JSON.stringify(filters) ? previous : undefined),
    enabled,
  });
  // The list's own rule: an active-status filter stays on `user:`, where a run starting adds a row.
  useLiveSubjects(enabled ? runListSubjects(devUserId, filters) : [], queryKey);
  return count.data ?? undefined;
}

/** A search's REST page with the replica's row laid over each run it holds; REST's retry permission and preference are kept.
 *  A run the replica *delivered* once and no longer holds is withdrawn and leaves; one it never delivered keeps REST's row. */
function withLiveRows(rest: RunPage, live: readonly ZeroRunRow[], delivered: ReadonlySet<string>): RunPage {
  const held = new Set(live.map((row) => row.jobId));
  const byId = new Map(live.flatMap((row) => {
    const run = runsOfRows([row])?.[0];
    return run ? [[row.jobId, run] as const] : [];
  }));
  const kept = rest.items.filter((run) => held.has(run.jobId) || !delivered.has(run.jobId));
  return { ...rest, items: kept.map((run) => { const fresh = byId.get(run.jobId); return fresh ? { ...fresh, canRetryAgent: run.canRetryAgent, humanPreference: run.humanPreference } : run; }) };
}

/** The viewer's reads of a window's runs beyond their stored rows, with the ids they were asked for. */
type WindowReads = ViewerReads & { readonly asked: ReadonlySet<string> };

/** The viewer's reads of a window's runs, asked again only when its ids change; a status change moves neither answer.
 *  The same viewer's last answer stays until the next lands; undefined until one does or where the route is absent. */
function useViewerReads(devUserId: string, items: readonly Run[] | undefined): WindowReads | undefined {
  const ids = (items ?? []).map((run) => run.jobId);
  const reads = useQuery({
    queryKey: runKeys.viewerReads(devUserId, ids.join(",")),
    queryFn: async ({ signal }) => {
      const answer = await fetchViewerReads(ids, signal);
      return answer ? { ...answer, asked: new Set(ids) } : null;
    },
    placeholderData: (previous, previousQuery) => (previousQuery?.queryKey[2] === devUserId ? previous : undefined),
    enabled: ids.length > 0,
  });
  return reads.data ?? undefined;
}

/** *items* with the viewer's reads over each run they asked about: Retry on or off, and the preference where it differs from the row's (null: none). */
function withViewerReads(items: readonly Run[], reads: WindowReads | undefined): readonly Run[] {
  if (!reads) return items;
  return items.map((run) => {
    if (!reads.asked.has(run.jobId)) return run;
    const preference = reads.preferences.get(run.jobId);
    return { ...run, canRetryAgent: reads.retry.has(run.jobId), ...(preference === undefined ? {} : { humanPreference: preference }) };
  });
}

/** One page of the viewer's runs: the replica's window while it answers, else REST, re-read as their runs change or a listed run
 *  moves; `enabled: false` holds the read and its subscription. `start` is the row a later page starts after, null when REST reached the page before. */
export function useRuns(
  devUserId: string,
  query: RunQuery = {},
  options: { enabled?: boolean; start?: ZeroRunCursor | null } = {},
) {
  const queryKey = runKeys.list(devUserId, query);
  const enabled = options.enabled !== false;
  const offset = query.offset ?? 0;
  // A page after the first opens by its start row; one without a row, or a search, is REST's to read.
  const reachable = options.start !== null && (offset === 0 || options.start !== undefined);
  const answer = useZeroRunList(reachable ? runListZeroArgs({ ...query, offset: 0 }, options.start ?? undefined) : undefined, enabled);
  const window = useRunWindow(answer, offset);
  // REST answers only when the replica will not: a connected one still answering is waited for.
  const viaRest = enabled && !window && answer !== ZERO_PENDING;
  const runs = useQuery({
    queryKey,
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await fetchRuns(query, signal)) ?? null,
    // Keeps `1–50 of 480` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous) => previous,
    enabled: viaRest,
  });
  const rest = viaRest ? runs.data : undefined;
  // A search's page comes from REST and its rows from the replica; a run that starts to match joins at the next edit.
  const searchIds = viaRest && query.q ? (rest?.items ?? []).map((run) => run.jobId) : [];
  const searched = useZeroRunsByIds(searchIds, enabled);
  // The ids `runs.byIds` has delivered for this page's ids, so a run it later withdraws can leave the page.
  const [delivered, setDelivered] = useState<{ key: string; ids: ReadonlySet<string> }>({ key: "", ids: new Set() });
  const deliveredKey = searchIds.join(",");
  const deliveredIds = new Set([...(delivered.key === deliveredKey ? delivered.ids : []), ...(Array.isArray(searched) ? searched.map((row) => row.jobId) : [])]);
  if (delivered.key !== deliveredKey || deliveredIds.size !== delivered.ids.size) setDelivered({ key: deliveredKey, ids: deliveredIds });
  const searchLive = viaRest && Boolean(query.q) && (searched === ZERO_PENDING || Array.isArray(searched));
  const live = useReplicatedStatus(searchLive ? undefined : rest);
  const next = window?.next;
  // Only a replica window needs them: REST's rows already carry Retry and the preference.
  const viewerReads = useViewerReads(devUserId, window?.items);
  const count = useRunCount(devUserId, query, (window?.items ?? []).map((run) => run.jobId).join(","), enabled && next !== undefined);
  // The viewer's runs appearing, finishing or going, plus each run REST still shows moving:
  // a replica showing it finished must not drop the subject whose notice brings the final read.
  useLiveSubjects(viaRest && !searchLive ? [...(enabled ? runListSubjects(devUserId, query) : []), ...activeJobSubjects(rest, live.staged)] : [], queryKey);
  // Same result object with the window or the replica's statuses laid over it; the data's type is unchanged.
  if (window) {
    const lowerBound = next !== undefined && count === undefined;
    const total = next === undefined ? window.total : Math.max(count ?? 0, window.offset + RUN_PAGE_SIZE + 1);
    const items = withViewerReads(window.items, viewerReads);
    return { ...runs, data: { ...window, items, total, ...(lowerBound ? { totalIsLowerBound: true } : {}) }, error: null } as typeof runs;
  }
  const restData = searchLive ? rest && (Array.isArray(searched) ? withLiveRows(rest, searched, deliveredIds) : rest) : live.data;
  return { ...runs, data: restData } as typeof runs;
}

/** Fetch expanded tasks together while their view is active; `live` re-reads them as the
 *  viewer's runs finish or go and, while scores are being stored, when that drain lands. */
export function useTaskRunBatch(
  devUserId: string,
  taskIds: readonly string[],
  limit: number,
  options: { live?: boolean; enabled?: boolean } = {},
) {
  const queryKey = runKeys.taskBatch(devUserId, taskIds, limit);
  const enabled = taskIds.length > 0 && (options.enabled ?? true);
  const batch = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (await fetchTaskRunBatch(taskIds, limit, signal)) ?? null,
    enabled,
  });
  const updating = [...(batch.data?.values() ?? [])].some((page) => page.scoresUpdating);
  useLiveSubjects([enabled && options.live && liveSubject.userRuns(devUserId),
    enabled && options.live && updating && liveSubject.scores], queryKey);
  return batch;
}

/** The viewer's queued and running runs: the replica's set while it answers, else REST re-read as runs
 *  start or end and on each listed run still moving. */
export function useActiveRuns(devUserId: string, query: RunQuery = {}) {
  const queryKey = runKeys.active(devUserId, query);
  const answer = useZeroActiveRuns(runActiveZeroArgs(query), true);
  const rows = Array.isArray(answer) ? (answer as readonly ZeroRunRow[]) : undefined;
  const window = useMemo<RunPage | undefined>(() => {
    const items = rows && runsOfRows(rows);
    return items && { items, total: items.length, limit: items.length, offset: 0 };
  }, [rows]);
  // REST answers only when the replica will not: a connected one still answering is waited for.
  const viaRest = !window && answer !== ZERO_PENDING;
  // An empty active list is exactly the state a new run interrupts: it waits on the
  // viewer's runs, and on each listed run still moving.
  const active = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (await fetchActiveRuns(query, signal)) ?? null,
    placeholderData: (previous) => previous,
    enabled: viaRest,
  });
  const live = useReplicatedStatus(viaRest ? active.data : undefined);
  useLiveSubjects(viaRest ? [...runListSubjects(devUserId, query), ...activeJobSubjects(active.data, live.staged)] : [], queryKey);
  // Same result object with the replica's set or its statuses laid over the rows; the data's type is unchanged.
  if (window) return { ...active, data: window, error: null } as typeof active;
  return { ...active, data: live.data } as typeof active;
}

export function useCancelRun() {
  const queryClient = useQueryClient();
  const [pendingIds, setPendingIds] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<ReadonlyMap<string, string>>(new Map());

  const cancel = useCallback(
    async (jobId: string) => {
      setPendingIds((current) => new Set(current).add(jobId));
      setErrors((current) => {
        const next = new Map(current);
        next.delete(jobId);
        return next;
      });

      try {
        await cancelRun(jobId);
        await queryClient.invalidateQueries({ queryKey: ["runs"] });
      } catch (error) {
        setErrors((current) =>
          new Map(current).set(
            jobId,
            error instanceof Error ? error.message : "Cancellation failed",
          ),
        );
      } finally {
        setPendingIds((current) => {
          const next = new Set(current);
          next.delete(jobId);
          return next;
        });
      }
    },
    [queryClient],
  );

  return { cancel, pendingIds, errors } as const;
}

export function useRetryAgentRun() {
  const queryClient = useQueryClient();
  const [pendingIds, setPendingIds] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<ReadonlyMap<string, string>>(new Map());

  const retry = useCallback(
    async (jobId: string) => {
      setPendingIds((current) => new Set(current).add(jobId));
      setErrors((current) => {
        const next = new Map(current);
        next.delete(jobId);
        return next;
      });
      try {
        await retryAgentRun(jobId);
        await queryClient.invalidateQueries({ queryKey: ["runs"] });
      } catch (error) {
        setErrors((current) =>
          new Map(current).set(
            jobId,
            error instanceof Error ? error.message : "Agent retry failed",
          ),
        );
      } finally {
        setPendingIds((current) => {
          const next = new Set(current);
          next.delete(jobId);
          return next;
        });
      }
    },
    [queryClient],
  );

  return { retry, pendingIds, errors } as const;
}
