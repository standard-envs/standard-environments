/**
 * TanStack Query over `runs-client.ts`.
 *
 * A file of its own rather than an append to `hooks.ts`, following
 * `dataset-pipeline-hooks.ts`: the runs surface is a page, not a module, so
 * nothing here belongs in the host's resource envelopes, and keeping it apart
 * means the streaming lane and this one do not edit the same file.
 */

import { hashKey, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { afterCurrentQueryReads, liveSubject, useLiveSubjects } from "@/lib/live-events";
import { ZERO_PENDING } from "@/lib/zero-connection";
import { useZeroActiveRuns, useZeroConnected, useZeroJobs, useZeroReplica, useZeroRunList, useZeroRunsByFamily, useZeroRunsByIds } from "@/lib/zero-reads";
import type { ZeroRunCursor, ZeroRunOutcome, ZeroRunRow } from "@/lib/zero-run-types";

import { cancelRun, retryAgentRun } from "./client";
import {
  fetchActiveRuns,
  fetchRuns,
  isActiveRunStatus,
  RUN_PAGE_SIZE,
  runFromZeroRow,
  runActiveRefusal,
  runActiveZeroArgs,
  runListRefusal,
  runListZeroArgs,
  runStatusSchema,
  zeroRunCursor,
  type Run,
  type RunPage,
  type RunQuery,
  type RunSort,
  type RunStatus,
  type RunTrialSummary,
} from "./runs-client";
import type { TaskRuns } from "./dataset-client";
import { createRunTrialSummaryLoader } from "./run-trial-summary-loader";
import { queryKeys } from "./hooks";
import { humanReviewKeys } from "./human-reviews-client";

const trialSummaryLoaders = new WeakMap<QueryClient, ReturnType<typeof createRunTrialSummaryLoader>>();

export const runKeys = {
  list: (devUserId: string, query: RunQuery) =>
    ["runs", "list", devUserId, query] as const,
  active: (devUserId: string, query: RunQuery) =>
    ["runs", "active", devUserId, query] as const,
  trialSummary: (userId: string, trialId: string) => ["runs", "trial-summary", userId, trialId] as const,
  trialSummaries: (userId: string, trialIds: readonly string[]) => ["runs", "trial-summaries", userId, trialIds] as const,
};

/** Refetch every read that counts saved decisions: run lists, task trial lists, trial pages.
 *  Each call names its key prefix; a predicate-only invalidation invalidates benchmark query results. */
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

/** A `runs.byFamily` row's public json, as far as a task's run list reads it. */
type FamilyRunJson = { status: RunStatus; trial_ids?: readonly string[]; trial_outcomes?: Readonly<Record<string, ZeroRunOutcome>> };

/** A finished run as `useLiveTaskRuns` serialises it: job, trial ids, public outcomes and the reader's held parts. */
type FinishedRun = [string, readonly string[], FamilyRunJson["trial_outcomes"] | null, ZeroRunRow["outcomeParts"] | null];

/** Re-read a task's run list as a run of its family finishes or is regraded; where no replica answers,
 *  as the viewer's own runs change. */
export function useLiveTaskRuns(task: { id: string; org: string; name: string }, devUserId: string): void {
  const client = useQueryClient();
  const answer = useZeroRunsByFamily(`${task.org}/${task.name}`, true);
  const rows = Array.isArray(answer) ? (answer as readonly ZeroRunRow[]) : undefined;
  // Trial rows are written as a run ends, so a run in flight, its stage and its cost change nothing listed.
  // Review finding (memoise this string) shown invalid: a 63-run family, 40 KB, serialises in 0.03 ms.
  const finished = rows && JSON.stringify(rows.flatMap((row) => {
    const run = row.row as FamilyRunJson;
    return isActiveRunStatus(run.status) ? [] : [[row.jobId, run.trial_ids ?? [], run.trial_outcomes, row.outcomeParts]];
  }));
  // Review finding (reset this for another task) shown invalid: only /tasks/[id] mounts the hook, keyed by id.
  const seen = useRef<string>(undefined);
  useEffect(() => {
    if (finished === undefined || seen.current === finished) return;
    const first = seen.current === undefined;
    seen.current = finished;
    const filter = { queryKey: queryKeys.taskRuns(task.id, devUserId), exact: true };
    void afterCurrentQueryReads(client, filter, async () => {
      // The first answer is news only where it names a trial the list read lacks, or scores a listed one
      // otherwise; a trial the list never holds for this reader costs that one read per page open.
      if (first) {
        const items = client.getQueryData<TaskRuns>(filter.queryKey)?.items;
        if (!items) return;
        const listed = new Map(items.map((run) => [run.trialId, run]));
        const news = (JSON.parse(finished) as FinishedRun[]).some(([, ids, own, parts]) => ids.some((id) => !listed.has(id))
          || [own, ...(parts ?? []).map((part) => part.outcomes)].some((outcomes) => Object.entries(outcomes ?? {}).some(([id, { reward, solved }]) => {
            const run = listed.get(id);
            // A part a key opens for its grades alone states no score.
            return run !== undefined && reward !== undefined && (run.reward !== reward || run.solved !== solved);
          })));
        if (!news) return;
      }
      await client.invalidateQueries(filter, { cancelRefetch: false });
    });
  }, [finished, client, task.id, devUserId]);
  // Review finding (also subscribe while disconnected) shown invalid: shown rows hold until the re-sync
  // replaces them, which re-reads above; the Runs list's `viaRest` waits the same way.
  useLiveSubjects(rows || answer === ZERO_PENDING ? [] : [liveSubject.userRuns(devUserId)], queryKeys.taskRuns(task.id, devUserId));
}

/** Cache completed details by viewer and share bounded reads across mounted tables; priority IDs read first. */
export function useRunTrialSummaries(userId: string, trialIds: readonly string[], priorityTrialIds: readonly string[] = trialIds) {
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
      const priority = new Set(priorityTrialIds);
      /** Read chunks in order, publishing each chunk before asking for the next. */
      const read = async (ids: readonly string[]) => {
        for (let offset = 0; offset < ids.length; offset += 100) {
          signal.throwIfAborted();
          const chunk = ids.slice(offset, offset + 100);
          const response = await load(userId, chunk, signal);
          for (const id of chunk) {
            summaries[id] = response[id] ?? null;
            client.setQueryData(runKeys.trialSummary(userId, id), summaries[id]);
          }
          client.setQueryData(queryKey, { ...summaries });
        }
      };
      await read(missing.filter((id) => priority.has(id)));
      await read(missing.filter((id) => !priority.has(id)));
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
  // A run the replica carries waits only on its stage. Any other run also hears its stored row's
  // write, which lands after the job's own write and carries the values the list reads.
  // Review: "two re-reads per change" was shown invalid: `job:` reads the run live at once, `job_stage:`
  // brings the stored selection once the row lands, and notices that meet a running read share one more.
  // Review: "settled shared rows miss stored-row notices" was shown invalid: this list never subscribed to a settled
  // run (the base filters the same way); the viewer's own reach it under `user_runs:`, and no other viewer ever did.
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
  return movesWithStatus(query) ? [liveSubject.user(devUserId), liveSubject.userRuns(devUserId)] : [liveSubject.userRuns(devUserId)];
}

/** What reorders a page sorted this way once its runs are listed: nothing (a submit time never moves), a status moving (heard on `user:` and each active run),
 *  or a regrade rewriting a finished run's reward (heard only on that job's stage). A sort added to `RunSort` fails `tsc` here until it is classified. */
const SORT_REORDERED_BY: Record<RunSort, "nothing" | "status" | "reward"> = { submitted_at: "nothing", status: "status", reward: "reward" };

/** What reorders the query's page once its runs are listed; the server sorts by submit time when none is given. */
function reorderedBy(query: RunQuery) {
  return SORT_REORDERED_BY[query.sort ?? "submitted_at"];
}

/** Whether a run's status moving changes which runs the query lists or their order: a filter to an active status, or a sort by status. */
function movesWithStatus(query: RunQuery) {
  return reorderedBy(query) === "status" || [query.status ?? []].flat().some(isActiveRunStatus);
}

// Review (#2172 round 2), shown invalid: saying the replica-answered case is unproven is what this follow-up exists to put at the code;
// when a real regrade attests it, this clause and the sentence in `okf/architectures/live-events.md` change together.
/** Every listed run's stage subject under a sort a regrade reorders, while REST reads the page: another viewer hears a regrade only as that job's stage event,
 *  so a run off the page, regraded into it by its new reward, is heard on no subject. A list the replica answers holds none, and showed one such run at once in one walk: observed, not proven. */
function orderStageSubjects(query: RunQuery, rest: RunPage | null | undefined) {
  return reorderedBy(query) === "reward" ? (rest?.items ?? []).map((run) => liveSubject.jobStage(run.jobId)) : [];
}

/** The stage subjects a search holds while `runs.byIds` answers or is awaited: under a status filter or sort, each run still active in the page. */
function searchStageSubjects(query: RunQuery, rest: RunPage | null | undefined) {
  return movesWithStatus(query) ? activeJobSubjects(rest, () => true) : [];
}

/** The runs a stored row set holds as REST lists them; undefined where a row the web code cannot parse leaves the page to REST. */
function runsOfRows(rows: readonly ZeroRunRow[]): Run[] | undefined {
  try {
    return rows.map(runFromZeroRow);
  } catch {
    return undefined;
  }
}

/** A replica window as a page: the first 50 rows, `next` the 50th row's cursor when a 51st row shows another page of the query asked,
 *  and the offset of the rows held while the next window's first answer loads. */
function useRunWindow(answer: ReturnType<typeof useZeroRunList>, offset: number, asked: string): RunPage | undefined {
  const rows = Array.isArray(answer) ? (answer as readonly ZeroRunRow[]) : undefined;
  const [shown, setShown] = useState<{ rows: readonly ZeroRunRow[]; offset: number; asked: string }>();
  // New rows are the ones the requested offset and query ask for; held rows keep the offset and query they arrived at.
  if (rows && shown?.rows !== rows) setShown({ rows, offset, asked });
  const current = rows && shown?.rows === rows;
  const shownOffset = current ? shown.offset : offset;
  // Held rows answering another query carry that query's cursor, which no page of this one starts after.
  const held = current && shown.asked !== asked;
  return useMemo(() => {
    const items = rows && runsOfRows(rows.slice(0, RUN_PAGE_SIZE));
    if (!rows || !items) return undefined;
    const next = rows.length > RUN_PAGE_SIZE && !held ? zeroRunCursor(rows[RUN_PAGE_SIZE - 1]!) : undefined;
    // Review (#2004), shown invalid: `total` here is the rows through the last one, as `RunPage.total` documents; its one reader
    // is the Next guard, which `next` decides first, and an optional total would push a missing-count case onto every REST caller.
    return { items, total: shownOffset + items.length, limit: RUN_PAGE_SIZE, offset: shownOffset, ...(next ? { next } : {}) };
  }, [rows, shownOffset, held]);
}

/** A search's REST page with the replica's row laid over each run it holds; REST's retry permission and preference are kept.
 *  A run the replica *delivered* once and no longer holds is withdrawn and leaves; one it never delivered keeps REST's row. */
function withLiveRows(rest: RunPage, live: readonly ZeroRunRow[], delivered: ReadonlySet<string>): RunPage {
  const held = new Set(live.map((row) => row.jobId));
  const byId = new Map(live.flatMap((row) => {
    const run = runsOfRows([row])?.[0];
    return run ? [[row.jobId, run] as const] : [];
  }));
  // Review (#1993), kept under SEC-1993's option B: a run `runs.byIds` never delivered may be lagging or withheld yet readable,
  // so REST's row stays, and `useRuns` re-reads REST when a complete answer's omitted ids change, which drops a revoked run.
  const kept = rest.items.filter((run) => held.has(run.jobId) || !delivered.has(run.jobId));
  return { ...rest, total: rest.total - (rest.items.length - kept.length), items: kept.map((run) => { const fresh = byId.get(run.jobId); return fresh ? { ...fresh, canRetryAgent: run.canRetryAgent, humanPreference: run.humanPreference } : run; }) };
}

/** Re-read REST's search page once each time a complete `runs.byIds` answer leaves out a different set of the page's ids, so `run_read` drops
 *  a run whose access went, which no subject the viewer holds announces (SEC-1993); `live` is undefined while rows are held or pending. */
// Review (pre-push) shown invalid: a run already left out for lag and then revoked keeps the same omitted set, so it waits for the next
// re-read; that is the narrow case the human accepted on choosing this design over dropping every omitted row (2026-11-21).
function useOmittedReread(
  searchIds: readonly string[], live: ReturnType<typeof useZeroRunsByIds>["rows"], queryKey: readonly unknown[], settled: boolean,
) {
  const queryClient = useQueryClient();
  const omitted = useMemo(() => {
    if (!Array.isArray(live)) return undefined;
    const answered = new Set(live.map((row) => row.jobId));
    // Sorted, so a re-sorted page leaving out the same runs is the same set.
    return searchIds.filter((id) => !answered.has(id)).sort().join(",");
  }, [searchIds, live]);
  // The omitted set last re-read, for the query it was read for: a new search or page starts its own.
  const reread = useRef({ key: "", omitted: "" });
  const key = hashKey(queryKey);
  useEffect(() => {
    // Only on the query's own settled page: a placeholder is the last search's, and a read in flight would absorb the re-read.
    if (!settled || omitted === undefined || (reread.current.key === key && reread.current.omitted === omitted)) return;
    reread.current = { key, omitted };
    if (omitted) void queryClient.invalidateQueries({ queryKey, exact: true });
  }, [settled, omitted, key, queryKey, queryClient]);
}

/** *items* with Retry on for the runs the signed-in viewer submitted; `retry_agent_job` refuses the click for a run they may no longer retry. */
function withViewerRetry(items: readonly Run[], viewerId: string): readonly Run[] {
  return items.map((run) => ({ ...run, canRetryAgent: viewerId !== "" && run.submittedBy === viewerId }));
}

/** One page of the viewer's runs: the replica's window, else REST where no replica is mounted or the query is one it cannot list, re-read as their runs
 *  change or a listed run moves; `enabled: false` holds the read. `start` is the row a later page starts after, null when REST reached the page before. */
export function useRuns(
  devUserId: string,
  query: RunQuery,
  options: { enabled?: boolean; start?: ZeroRunCursor | null } = {},
) {
  const queryKey = runKeys.list(devUserId, query);
  // A query the page refuses asks nothing: no replica read, no REST page and no subscription.
  const refusal = runListRefusal(query, options.start, useZeroReplica());
  const enabled = options.enabled !== false && !refusal;
  const offset = query.offset ?? 0;
  // A page after the first opens by its start row; one without a row, or a search, is REST's to read.
  const reachable = options.start !== null && (offset === 0 || options.start !== undefined);
  const zeroArgs = reachable ? runListZeroArgs({ ...query, offset: 0 }, options.start ?? undefined) : undefined;
  const answer = useZeroRunList(zeroArgs, enabled);
  const window = useRunWindow(answer, offset, JSON.stringify(zeroArgs));
  // REST answers only with no replica mounted, or for a query none can list: a mounted one is waited for, offline or not yet complete,
  // and the rows it showed stay.
  const viaRest = enabled && !window && answer !== ZERO_PENDING;
  const runs = useQuery({
    queryKey,
    // `null` rather than `undefined`: TanStack Query treats an `undefined`
    // resolution as a bug and throws, and "the route is not deployed" is a
    // legitimate answer this surface has to render.
    queryFn: async ({ signal }) =>
      (await fetchRuns(query, signal)) ?? null,
    // Keeps `1–50` steady while the next page loads instead of
    // collapsing the header to a dash on every click.
    placeholderData: (previous, previousQuery) => heldForSubmitter(previous, previousQuery, query),
    enabled: viaRest,
  });
  const rest = viaRest ? runs.data : undefined;
  // A search's page comes from REST and its rows from the replica; a run that starts to match joins at the next edit.
  const restItems = rest?.items;
  const searchIds = useMemo(() => (viaRest && query.q ? (restItems ?? []).map((run) => run.jobId) : []), [viaRest, query.q, restItems]);
  const { rows: searched, held } = useZeroRunsByIds(searchIds, enabled);
  // The ids `runs.byIds` has delivered for this page's ids, so a run it later withdraws can leave the page.
  const [delivered, setDelivered] = useState<{ key: string; ids: ReadonlySet<string> }>({ key: "", ids: new Set() });
  const deliveredKey = useMemo(() => searchIds.join(","), [searchIds]);
  const deliveredIds = useMemo(() => new Set([...(delivered.key === deliveredKey ? delivered.ids : []), ...(Array.isArray(searched) ? searched.map((row) => row.jobId) : [])]), [delivered, deliveredKey, searched]);
  // Review (#2004), shown invalid: this adjusts state during render only when the page's ids or the delivered count change,
  // and the new state makes both match, so it settles in one extra pass, as React documents for state derived from props.
  if (delivered.key !== deliveredKey || deliveredIds.size !== delivered.ids.size) setDelivered({ key: deliveredKey, ids: deliveredIds });
  useOmittedReread(searchIds, held ? undefined : searched, queryKey, !runs.isPlaceholderData && !runs.isFetching);
  const searchLive = viaRest && Boolean(query.q) && (searched === ZERO_PENDING || Array.isArray(searched));
  const live = useReplicatedStatus(searchLive ? undefined : rest);
  // `runs.byIds` reapplies none of a search's filters or order: a status filter or sort keeps each moving run's stage subject, and a list keeps each moving run's subject.
  // A page sorted by reward, search or list, also keeps every listed run's, while REST reads the page, since a regrade rewrites a finished run's reward.
  // Review findings (the order subjects follow `rest`, which `placeholderData` keeps from the previous query; they overlap `activeJobSubjects`), shown invalid:
  // the other sets read the same `rest`, and dropping subjects while a page loads reopens the stream twice per change; filtering to finished runs would drop the
  // active runs' stage subjects from a reward-sorted search the replica answers, where `searchStageSubjects` holds none, and `useLiveReads` already de-duplicates.
  const searchStages = searchLive ? searchStageSubjects(query, rest) : [];
  useLiveSubjects(viaRest ? [...(enabled ? runListSubjects(devUserId, query) : []), ...orderStageSubjects(query, rest), ...(searchLive ? searchStages : activeJobSubjects(rest, live.staged))] : [], queryKey);
  const windowData = useMemo<RunPage | undefined>(() => window && { ...window, items: withViewerRetry(window.items, devUserId) }, [window, devUserId]);
  const restData = useMemo(() => (searchLive ? rest && (Array.isArray(searched) ? withLiveRows(rest, searched, deliveredIds) : rest) : live.data), [searchLive, rest, searched, deliveredIds, live.data]);
  // Same result object with the window or the replica's statuses laid over it; the data's type is unchanged.
  if (refusal) return { ...runs, data: undefined, error: refusal } as typeof runs;
  if (windowData) return { ...runs, data: windowData, error: null } as typeof runs;
  return { ...runs, data: restData } as typeof runs;
}

/** The page held while the next loads, unless it was read for another submitter: Only mine moves between the viewer's runs and everyone's. */
function heldForSubmitter(
  previous: RunPage | null | undefined,
  previousQuery: { queryKey: readonly unknown[] } | undefined,
  query: RunQuery,
) {
  // Review finding (#1932), shown invalid: `runKeys.list` and `runKeys.active` both end with the query, and the REST test
  // in runs-lists.test.tsx fails if a key change makes this read the wrong element, as the held page would then stay.
  return (previousQuery?.queryKey.at(-1) as RunQuery | undefined)?.submittedBy === query.submittedBy ? previous : undefined;
}

/** The viewer's queued and running runs: the replica's set, else REST where no replica is mounted or the query is one it cannot list,
 *  re-read as runs start or end and on each listed run still moving. */
export function useActiveRuns(devUserId: string, query: RunQuery) {
  const queryKey = runKeys.active(devUserId, query);
  // A query the page refuses asks nothing, the replica or REST.
  const refusal = runActiveRefusal(query, useZeroReplica());
  const answer = useZeroActiveRuns(refusal ? undefined : runActiveZeroArgs(query), true);
  const rows = Array.isArray(answer) ? (answer as readonly ZeroRunRow[]) : undefined;
  const window = useMemo<RunPage | undefined>(() => {
    const items = rows && runsOfRows(rows);
    return items && { items, total: items.length, limit: items.length, offset: 0 };
  }, [rows]);
  // REST answers only with no replica mounted, or for a query none can list: a mounted one is waited for, offline or not yet complete,
  // and the rows it showed stay.
  const viaRest = !refusal && !window && answer !== ZERO_PENDING;
  // An empty active list is exactly the state a new run interrupts: it waits on the
  // viewer's runs, and on each listed run still moving.
  const active = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (await fetchActiveRuns(query, signal)) ?? null,
    placeholderData: (previous, previousQuery) => heldForSubmitter(previous, previousQuery, query),
    enabled: viaRest,
  });
  const live = useReplicatedStatus(viaRest ? active.data : undefined);
  useLiveSubjects(viaRest ? [...runListSubjects(devUserId, query), ...activeJobSubjects(active.data, live.staged)] : [], queryKey);
  // Same result object with the replica's set or its statuses laid over the rows; the data's type is unchanged.
  if (refusal) return { ...active, data: undefined, error: refusal } as typeof active;
  if (window) return { ...active, data: window, error: null } as typeof active;
  return { ...active, data: live.data } as typeof active;
}

/** Cancel single jobs, tracking the requests in flight, the ones the server accepted and each refusal. */
export function useCancelRun() {
  const queryClient = useQueryClient();
  const [pendingIds, setPendingIds] = useState<ReadonlySet<string>>(new Set());
  const [requestedIds, setRequestedIds] = useState<ReadonlySet<string>>(new Set());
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
        // Review findings shown invalid: group reads re-run on `run_group:` (notified by this stamp), and
        // the Runs list already says "cancel requested" from each row's own cancelRequestedAt.
        setRequestedIds((current) => new Set(current).add(jobId));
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

  return { cancel, pendingIds, requestedIds, errors } as const;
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
