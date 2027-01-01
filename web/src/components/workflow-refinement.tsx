"use client";

import { useQuery, useQueryClient, type UseQueryOptions } from "@tanstack/react-query";
import { Clock } from "lucide-react";
import { useEffect, useEffectEvent, useMemo, type ReactNode } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { fetchAnalysisLaunchOptions, pluginLaunchOptionsKey } from "@/data/analyses-client";
import {
  fetchRefinementList,
  fetchWorkflowRefinement,
  recordsOf,
  refinementKeys,
  withoutStarts,
  type JobPlugin,
  type RefinementWorkflow,
  type WorkflowRecords,
} from "@/data/refinement-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { accessFailure } from "@/lib/benchmark-query";
import { useIdentity } from "@/lib/identity";
import { type LiveEvents, liveSubject, useLiveEvents, useLiveSubjects } from "@/lib/live-events";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

import { RoundChip } from "./workflow-round";

export const UNAVAILABLE = "Refinement is unavailable. Try again later.";
const STALE = "Could not refresh refinement results.";

/** What a failed press says: the service's own sentence for a refusal, else that it is unavailable. */
export function refusalOf(error: unknown): string {
  // A 422 here is the service's: what these pages send always passes the route's own checks.
  return error instanceof DatasetRequestError &&
    (error.status === 402 || error.status === 409 || error.status === 422)
    ? error.message
    : UNAVAILABLE;
}

/** A failure in the error color, with Retry where reading again can help. */
export function Failure({ text, onRetry }: { text: string; onRetry?: () => void }) {
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
      <span><CreditRefusalText text={text} /></span>
      {onRetry ? (
        <button type="button" className="button-secondary" onClick={onRetry}>
          Retry
        </button>
      ) : null}
    </p>
  );
}

/** Whether Settings, Plugins lets the reader start *plugin*'s jobs; null until that is known or while not *asked*.
 * Until then no press is drawn, so none shows and then goes. */
export function useSwitchedOn(plugin: JobPlugin, asked = true): boolean | null {
  const { identity } = useIdentity();
  const options = useQuery({
    queryKey: pluginLaunchOptionsKey(identity.userId, identity.role, plugin),
    queryFn: ({ signal }) => fetchAnalysisLaunchOptions(signal, plugin),
    enabled: asked,
  });
  // A part of the page that doesn't ask can still find another part's answer in the cache.
  if (!asked || options.isPending) return null;
  // With no answer the presses are drawn: a job the switch refuses is refused at its admission too.
  // Review note: `unknown_plugin` is no answer either, and needs an image without this repository's own manifests.
  return !options.data?.refusal;
}

/** A form that starts one of *plugin*'s jobs, or why there is none for its reader. */
export function SwitchedOn({ plugin, children }: { plugin: JobPlugin; children: ReactNode }) {
  const on = useSwitchedOn(plugin);
  if (on === null) return <p role="status" className="text-sm text-faint">Loading form…</p>;
  if (on) return children;
  // Review note: it fits every refusal. With nothing picked these two run on the person's defaults, so only the switch refuses.
  return <Failure text="This is not switched on for your account. An admin can switch it on under Settings, Plugins." />;
}

/** One workflow's records and whether the last re-read of them failed. */
export interface WorkflowRefinement {
  readonly records: WorkflowRecords;
  readonly stale: boolean;
  readonly retry: () => void;
}

// A batch and a detail can start in the same millisecond and finish in either order.
let readSequence = 0;
type WorkflowRead = WorkflowRecords & { readOrder?: number };

/** Compare successful reads by start order, even if the older one answered last. */
function newerBatch(batch: { readOrder: number } | undefined, detail: WorkflowRead | undefined): boolean {
  return (batch?.readOrder ?? 0) > (detail?.readOrder ?? 0);
}

/** One mounted row, including the time its folder is still loading. */
class ListVisit {
  notices = 0;
  waitingAtStart = false;

  /** The signed detail key shared with this workflow's page. */
  constructor(readonly key: ReturnType<typeof refinementKeys.workflow>) {}
}

// 2026-12-27, STA-1729: starting before admission left a row at 7 runs instead of 9. Use ADR-0049's opening deadline.
const LIST_READY_DEADLINE_MS = 1_000;

/** Allow one shared batch to proceed on admission, omission, disconnect or the opening deadline. */
// polling-allowed: blocking waitForListStream One deadline releases a single read if the stream never answers.
async function waitForListStream(live: LiveEvents, subjects: string[], signal: AbortSignal) {
  const { promise, resolve } = Promise.withResolvers<void>();
  const stop = live.whenSubjectsSettle(subjects, resolve);
  const deadline = setTimeout(resolve, LIST_READY_DEADLINE_MS);
  /** Release a cancelled batch without starting HTTP. */
  const abort = () => resolve();
  signal.addEventListener("abort", abort);
  try {
    await promise;
    signal.throwIfAborted();
  } finally {
    clearTimeout(deadline);
    signal.removeEventListener("abort", abort);
    stop();
  }
}

/** Once a folder allows refinement, share its batch of documents and the mounted rows' starting counts. */
function useRefinementList(userId: string, enabled: boolean, visit?: ListVisit) {
  const client = useQueryClient();
  const live = useLiveEvents();
  return useQuery({
    queryKey: refinementKeys.list(userId),
    meta: { visit, enabled },
    queryFn: /** Snapshot the mounted rows before fetching. */ async ({ queryKey, signal }) => {
      // The first enabled observer can start the read before its siblings subscribe.
      await Promise.resolve();
      signal.throwIfAborted();
      const query = client.getQueryCache().find({ queryKey });
      const mounted = new Map<ListVisit, string>();
      for (const observer of query?.observers ?? []) {
        const row = observer.options.meta?.visit;
        if (row instanceof ListVisit) {
          const subject = liveSubject.refinement(row.key[2]);
          if (subject) mounted.set(row, subject);
        }
      }
      if (live) await waitForListStream(live, [...mounted.values()], signal);
      signal.throwIfAborted();
      const readOrder = ++readSequence;
      const rows = new Map<ListVisit, BatchStart>();
      for (const observer of query?.observers ?? []) {
        const row = observer.options.meta?.visit;
        if (!(row instanceof ListVisit)) continue;
        const subject = mounted.get(row);
        if (!subject) continue;
        row.waitingAtStart = !observer.options.meta?.enabled;
        rows.set(row, { notices: row.notices, revision: live?.heardRevision(subject) ?? 0 });
      }
      return { readOrder, rows, documents: await fetchRefinementList(signal) };
    },
    enabled: /** A late folder takes over heartbeat recovery if the original readers have left. */ (query) => {
      if (!enabled || !visit?.waitingAtStart || query.state.status !== "error") return enabled;
      return !query.observers.some(({ options: { meta } }) =>
        meta?.enabled && meta.visit instanceof ListVisit && !meta.visit.waitingAtStart);
    },
    staleTime: /** Reuse this visit's batch. */ (query) => visit && query.state.data?.rows.has(visit) ? Infinity : 0,
  });
}

type BatchStart = { notices: number; revision: number };

/** Listen during setup, then hand coverage to the detail key once, even across later list refreshes. */
function useListNotices(visit: ListVisit, listening: boolean, start: BatchStart | undefined) {
  const live = useLiveEvents();
  const seeded = start !== undefined;
  const coverage = useEffectEvent(/** Admission can follow the deadline without a change frame. */ () =>
    start && { revision: start.revision, notified: visit.notices !== start.notices });
  useEffect(/** Keep the same keyed subscription while the row remains seeded. */ () => {
    if (!live || !listening) return;
    const subject = liveSubject.refinement(visit.key[2]);
    if (!subject) return;
    if (seeded) return live.add([subject], visit.key, undefined, true, coverage());
    // Frames and reconnects have revisions. A fresh admission can cover a gap without either.
    return live.add([subject], /** Record changes and fresh admissions during setup. */ () => {
      visit.notices++;
    });
  }, [live, visit, listening, seeded]);
}

/** One workflow's own read, in the shape both the list card and the workflow's page cache. */
async function readWorkflow(workflowId: string, signal: AbortSignal): Promise<WorkflowRead> {
  // Let a same-turn unmount cancel the detail before it reaches the service.
  await Promise.resolve();
  signal.throwIfAborted();
  const readOrder = ++readSequence;
  return { ...recordsOf([await fetchWorkflowRefinement(workflowId, signal)], workflowId), readOrder };
}

/** The shared workflow detail cache, with refused records hidden until an authorized read succeeds. */
function useWorkflowDetail(
  key: ReturnType<typeof refinementKeys.workflow>,
  starts: boolean | null,
  options: Pick<UseQueryOptions<WorkflowRecords>, "enabled" | "initialData" | "initialDataUpdatedAt" | "staleTime">,
) {
  const client = useQueryClient();
  useObserveQueryRefusals();
  const refused = keyRefusal(client, key);
  const one = useQuery({
    ...options,
    queryKey: key,
    queryFn: ({ signal }) => readWorkflow(key[2], signal),
    select: starts ? undefined : withoutStarts,
    // A refresh can equal the cached detail yet replace a different list seed.
    notifyOnChangeProps: refused || options.initialData ? "all" : undefined,
  });
  const refusal = accessFailure(one.error) ? one.error : refused;
  const failed = refusal !== undefined || one.isError;
  let failureText = UNAVAILABLE;
  if (refusal instanceof DatasetRequestError) {
    failureText = refusal.status === 404 ? "Refinement results were not found." : "You don't have access to these refinement results.";
  }
  return { data: refusal === undefined ? one.data : undefined, isError: failed, failureText, refetch: one.refetch };
}

/** The records of one workflow, seeded from the list and re-read on its own notices; null until there are some. */
export function useWorkflowRefinement(workflowId: string, userId: string, setUp: boolean, pending = false): WorkflowRefinement | null {
  const visit = useMemo(() => new ListVisit(refinementKeys.workflow(userId, workflowId)), [userId, workflowId]);
  const client = useQueryClient();
  const list = useRefinementList(userId, setUp, visit);
  const start = list.data?.rows.get(visit);
  const { isSuccess, isFetching, refetch } = list;
  useEffect(/** Include folders that mounted during an older batch. */ () => {
    if (setUp && isSuccess && !start && !isFetching) void refetch({ cancelRefetch: false });
  }, [setUp, isSuccess, start, isFetching, refetch]);
  const documents = list.data?.documents;
  const seed = useMemo(/** Resolve this visit's workflow. */ () =>
    start && documents && recordsOf(documents, workflowId), [start, documents, workflowId]);
  const starts = useSwitchedOn("workflow-refinement", setUp);
  const visibleSeed = useMemo(/** Apply the same action policy as the detail. */ () =>
    seed && !starts ? withoutStarts(seed) : seed, [seed, starts]);
  const one = useWorkflowDetail(visit.key, starts, {
    enabled: setUp && !!seed,
    initialData: seed,
    initialDataUpdatedAt: list.dataUpdatedAt,
    staleTime: Infinity,
  });
  useListNotices(visit, setUp || pending, setUp ? start : undefined);
  if (!setUp || !one.data) return null;
  const detail = client.getQueryData<WorkflowRead>(visit.key);
  const records = visibleSeed && newerBatch(list.data, detail) ? visibleSeed : one.data;
  return { records, stale: one.isError, retry: () => void one.refetch() };
}

/** Read full records on the workflow and lane pages, then follow that workflow's notices. */
export function useWorkflowRecords(workflowId: string, userId: string) {
  const client = useQueryClient();
  const key = refinementKeys.workflow(userId, workflowId);
  const starts = useSwitchedOn("workflow-refinement");
  const one = useWorkflowDetail(key, starts, {
    staleTime: /** A retained stream need not send another ready frame when a list row opens. */ (query) => {
      const batch = client.getQueryData<{ readOrder: number }>(refinementKeys.list(userId));
      return query.state.data?.rounds === null || newerBatch(batch, query.state.data) ? 0 : Infinity;
    },
  });
  useLiveSubjects([liveSubject.refinement(workflowId)], key);
  return one;
}

/** Said once for the whole card when the service does not answer the list; each row then shows its runs alone. */
export function RefinementNotice({ userId }: { userId: string }) {
  const list = useRefinementList(userId, false);
  const live = useLiveEvents();
  useEffect(/** Recover a failed batch on heartbeat without subscribing it to row changes. */ () => {
    if (list.isError) return live?.add([], refinementKeys.list(userId));
  }, [list.isError, live, userId]);
  if (!list.isError) return null;
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 px-4 py-3 text-sm text-err">
      {list.data ? STALE : UNAVAILABLE}
      <button type="button" className="button-secondary" onClick={() => void list.refetch()}>
        Retry
      </button>
    </p>
  );
}

const WORKFLOW_CHIPS: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  working: ["Working", "accent"],
  review: ["Plan ready for review", "warn"],
};

/** Show the service status and distinguish an empty activity list from an absent one. */
export function WorkflowStatus({ workflow }: { workflow: RefinementWorkflow }) {
  const [label, tone] = WORKFLOW_CHIPS[workflow.status] ?? [workflow.status, "neutral"];
  return (
    <>
      {workflow.status !== "idle" && !workflow.problem ? <Chip tone={tone}>{label}</Chip> : null}
      {workflow.active?.length === 0 ? <Chip>Nothing running</Chip> : null}
    </>
  );
}

/** `1 lane`, `2 lanes`. */
export function counted(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/** Label workflow activity that has no corresponding round status. */
function activePhaseChip(phase: string) {
  if (phase === "master_due") return <Chip tone="accent">Starts at the next wake</Chip>;
  if (phase === "importing") return <Chip tone="accent">Importing</Chip>;
  return <RoundChip status={phase} />;
}

/** The line under a workflow's name: its status, the service's counts and what is wrong with it. */
export function WorkflowRefinementLine({ refinement, statusInHeading }: { refinement: WorkflowRefinement; statusInHeading?: boolean }) {
  const { workflow, lanes } = refinement.records;
  return (
    <div className="mb-3 space-y-1.5">
      {workflow ? (
        <p className="flex flex-wrap items-center gap-2 text-sm tabular-nums">
          {statusInHeading ? null : <WorkflowStatus workflow={workflow} />}
          <span className="font-mono text-xs">
            {counted(workflow.lanesOn, "lane")} on · {counted(workflow.runs, "run")}
          </span>
          {/* recordsOf converts omitted lane and waiting counts to null for both list and detail reads. */}
          {workflow.lanes !== null ? <>· <span className="font-mono text-xs">{counted(workflow.lanes, "lane")} total</span></> : null}
          {workflow.open !== null ? (
            <>
              ·
              {workflow.open ? (
                <Chip tone="warn"><Clock aria-hidden size={12} />{workflow.open} waiting for a round</Chip>
              ) : <span className="text-muted">0 waiting for a round</span>}
            </>
          ) : null}
        </p>
      ) : lanes.length === 0 ? (
        <p className="text-sm text-faint">No refinement records yet.</p>
      ) : null}
      {workflow?.active?.length ? (
        <ul aria-label="Active phases" className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {workflow.active.map(({ kind, lane, phase }, index) => (
            <li key={index} className="flex min-w-0 flex-wrap items-center gap-2 wrap-anywhere text-xs">
              {lane ?? kind}
              {activePhaseChip(phase)}
            </li>
          ))}
        </ul>
      ) : null}
      {workflow?.review?.length ? (
        <p className="text-xs tabular-nums text-warn">
          {counted(workflow.review.length, "plan")} waiting for review: {workflow.review.map(({ kind, lane }) => lane ?? kind).join(", ")}
        </p>
      ) : null}
      {workflow?.problem ? <p className="text-sm text-err"><CreditRefusalText text={workflow.problem} /></p> : null}
      {refinement.stale ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 text-sm text-err">
          {STALE}
          <button type="button" className="button-secondary" onClick={refinement.retry}>
            Retry
          </button>
        </p>
      ) : null}
    </div>
  );
}
