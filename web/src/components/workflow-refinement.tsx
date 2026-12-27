"use client";

import { useQuery, useQueryClient, type UseQueryOptions } from "@tanstack/react-query";
import type { ReactNode } from "react";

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
import { liveSubject, useLiveSubjects } from "@/lib/live-events";
import { keyRefusal, useObserveQueryRefusals } from "@/lib/zero-revocation-gate";

export const UNAVAILABLE = "Refinement is unavailable. Try again later.";
const STALE = "Could not refresh refinement results.";

/** What a failed press says: the service's own sentence for a refusal, else that it is unavailable. */
export function refusalOf(error: unknown): string {
  // A 422 here is the service's: what these pages send always passes the route's own checks.
  return error instanceof DatasetRequestError && (error.status === 409 || error.status === 422) ? error.message : UNAVAILABLE;
}

/** A failure in the error color, with Retry where reading again can help. */
export function Failure({ text, onRetry }: { text: string; onRetry?: () => void }) {
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
      {text}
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
  if (on === null) return <p role="status" className="font-mono text-[11px] text-faint">Loading form…</p>;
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

/** Every workflow's records, asked for once however many rows ask, and only once one is set up. */
function useRefinementList(userId: string, enabled: boolean) {
  return useQuery({
    queryKey: refinementKeys.list(userId),
    queryFn: ({ signal }) => fetchRefinementList(signal),
    enabled,
  });
}

/** One workflow's own read, in the shape both the list card and the workflow's page cache. */
async function readWorkflow(workflowId: string, signal: AbortSignal): Promise<WorkflowRecords> {
  return recordsOf([await fetchWorkflowRefinement(workflowId, signal)], workflowId);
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
    notifyOnChangeProps: refused ? "all" : undefined,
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
export function useWorkflowRefinement(workflowId: string, userId: string, setUp: boolean): WorkflowRefinement | null {
  const list = useRefinementList(userId, setUp);
  const seed = list.data && recordsOf(list.data, workflowId);
  const key = refinementKeys.workflow(userId, workflowId);
  const starts = useSwitchedOn("workflow-refinement", setUp);
  const one = useWorkflowDetail(key, starts, {
    enabled: setUp && seed !== undefined,
    initialData: seed,
    initialDataUpdatedAt: list.dataUpdatedAt,
    // The list answers no rounds, and with hidden lanes the rounds decide what stays, so then they are read at once.
    staleTime: (query) => (query.state.data?.workflow?.hideOff && query.state.data.rounds === null ? 0 : Infinity),
  });
  useLiveSubjects([setUp && liveSubject.refinement(workflowId)], key);
  if (!setUp || !one.data) return null;
  return { records: one.data, stale: one.isError, retry: () => void one.refetch() };
}

/** The records of one workflow for its own page, which reads no list, re-read on the workflow's notices. */
export function useWorkflowRecords(workflowId: string, userId: string) {
  const key = refinementKeys.workflow(userId, workflowId);
  const starts = useSwitchedOn("workflow-refinement");
  const one = useWorkflowDetail(key, starts, {
    // The list card may have cached the workflow with no runs or rounds, which this page shows.
    // Review note: Infinity leaves no return visit stale. The page subscribes anew, and a newly ready stream
    // re-reads what it newly hears (LiveEvents.onReady; the test "on coming back").
    staleTime: (query) => (query.state.data?.rounds === null ? 0 : Infinity),
  });
  useLiveSubjects([liveSubject.refinement(workflowId)], key);
  return one;
}

/** Said once for the whole card when the service does not answer the list; each row then shows its runs alone. */
export function RefinementNotice({ userId }: { userId: string }) {
  const list = useRefinementList(userId, false);
  if (!list.isError) return null;
  return (
    <p role="alert" className="flex flex-wrap items-center gap-2 px-4 py-3 font-mono text-[11.5px] text-err">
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

/** The workflow's status in its own color: none while idle, and a status this page doesn't know as its word. */
function WorkflowStatus({ workflow }: { workflow: RefinementWorkflow }) {
  // A broken or missing workflow says why in a sentence of its own instead.
  if (workflow.status === "idle" || workflow.problem) return null;
  const [label, tone] = WORKFLOW_CHIPS[workflow.status] ?? [workflow.status, "neutral"];
  return <Chip tone={tone}>{label}</Chip>;
}

/** `1 lane`, `2 lanes`. */
export function counted(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/** The line under a workflow's name: its status, the service's counts and what is wrong with it. */
export function WorkflowRefinementLine({ refinement }: { refinement: WorkflowRefinement }) {
  const { workflow, lanes } = refinement.records;
  return (
    <div className="mb-2 space-y-1">
      {workflow ? (
        <p className="flex flex-wrap items-center gap-2">
          <WorkflowStatus workflow={workflow} />
          <span className="font-mono text-[10.5px] text-faint">
            {counted(workflow.lanesOn, "lane")} on · {counted(workflow.runs, "run")}
          </span>
        </p>
      ) : lanes.length === 0 ? (
        <p className="font-mono text-[11px] text-faint">No refinement records yet.</p>
      ) : null}
      {workflow?.problem ? <p className="text-[11.5px] text-err">{workflow.problem}</p> : null}
      {refinement.stale ? (
        <p role="alert" className="flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-err">
          {STALE}
          <button type="button" className="button-secondary" onClick={refinement.retry}>
            Retry
          </button>
        </p>
      ) : null}
    </div>
  );
}
