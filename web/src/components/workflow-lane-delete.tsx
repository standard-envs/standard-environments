"use client";

import {
  useQueryClient,
  type InfiniteData,
  type Query,
  type QueryClient,
} from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { refinementCardsKey } from "@/data/refinement-cards-client";
import {
  refinementKeys,
  type CustomRefinements,
  type fetchWorkflowDatabases,
  type WorkflowEventPage,
  type WorkflowRecords,
} from "@/data/refinement-client";
import { traceKeys, type TraceFolderDetail } from "@/data/traces-client";
import {
  deleteWorkflowLane,
  workflowKeys,
  type WorkflowLane,
  type WorkflowRun,
} from "@/data/workflow-runs-client";

/** Cached infinite page shape written by `useRunPages` (`workflow-runs.tsx`). */
interface WorkflowRunPage {
  readonly runs: readonly WorkflowRun[];
  readonly readAt: number;
}

/** Cached workflow databases shape written by `fetchWorkflowDatabases`. */
type WorkflowDatabases = Awaited<ReturnType<typeof fetchWorkflowDatabases>>;

/** Options controlling whether active queries refetch after cache cleanup. */
export interface DropDeletedLaneOptions {
  /** Use `"none"` on the lane page so mounted lane reads do not refetch before redirect. */
  readonly refetchType?: "active" | "inactive" | "all" | "none";
}

/** State and actions for deleting one owned lane from a row or lane header. */
export interface WorkflowLaneDeletion {
  readonly confirming: boolean;
  readonly deleting: boolean;
  readonly error: string | null;
  readonly ask: () => void;
  readonly keep: () => void;
  readonly confirm: () => Promise<void>;
}

/** Use an error's own sentence, or *fallback* when it has none. */
function errorText(cause: unknown, fallback: string): string {
  return cause instanceof Error ? cause.message : fallback;
}

/** Collect every cached run ID belonging to *name* before list caches are updated or removed. */
function collectDeletedRunIds(
  queryClient: QueryClient,
  userId: string,
  workflowId: string,
  name: string,
): Set<string> {
  const ids = new Set<string>();
  const lanes = queryClient.getQueryData<WorkflowLane[]>(workflowKeys.lanes(userId, workflowId));
  for (const row of lanes ?? []) {
    if (row.name === name) ids.add(row.newest.run_id);
  }
  const lanePages = queryClient.getQueryData<InfiniteData<WorkflowRunPage>>(
    workflowKeys.runs(userId, workflowId, name),
  );
  for (const page of lanePages?.pages ?? []) {
    for (const run of page.runs) ids.add(run.run_id);
  }
  const workflowPages = queryClient.getQueryData<InfiniteData<WorkflowRunPage>>(
    workflowKeys.runs(userId, workflowId),
  );
  for (const page of workflowPages?.pages ?? []) {
    for (const run of page.runs) {
      if (run.lane === name) ids.add(run.run_id);
    }
  }
  for (const query of queryClient.getQueryCache().findAll({ queryKey: refinementKeys.events(userId, workflowId) })) {
    const data = query.state.data as InfiniteData<WorkflowEventPage> | undefined;
    for (const page of data?.pages ?? []) {
      for (const event of page.events) {
        if (event.run.lane === name) ids.add(event.run.id);
      }
    }
  }
  return ids;
}

/** Collect every cached round ID belonging to *name* before workflow and round caches are pruned. */
function collectDeletedRoundIds(
  queryClient: QueryClient,
  userId: string,
  workflowId: string,
  name: string,
): Set<string> {
  const ids = new Set<string>();
  const records = queryClient.getQueryData<WorkflowRecords>(refinementKeys.workflow(userId, workflowId));
  for (const round of records?.rounds ?? []) {
    if (round.lane === name) ids.add(round.id);
  }
  for (const run of records?.runs ?? []) {
    if (run.lane !== name) continue;
    if (run.round) ids.add(run.round);
    for (const roundId of run.rounds) ids.add(roundId);
  }
  const custom = queryClient.getQueryData<CustomRefinements>(refinementKeys.custom(userId, workflowId));
  for (const row of custom?.rows ?? []) {
    if (row.lane === name && row.round) ids.add(row.round);
  }
  for (const query of queryClient.getQueryCache().findAll({
    queryKey: [...refinementKeys.custom(userId, workflowId), "earlier"],
  })) {
    const data = query.state.data as InfiniteData<CustomRefinements> | undefined;
    for (const page of data?.pages ?? []) {
      for (const row of page.rows) {
        if (row.lane === name && row.round) ids.add(row.round);
      }
    }
  }
  for (const query of queryClient.getQueryCache().findAll({ queryKey: refinementKeys.events(userId, workflowId) })) {
    const data = query.state.data as InfiniteData<WorkflowEventPage> | undefined;
    for (const page of data?.pages ?? []) {
      for (const event of page.events) {
        if (event.run.lane === name && event.result?.round) ids.add(event.result.round);
      }
    }
  }
  for (const query of queryClient.getQueryCache().findAll({ queryKey: refinementKeys.roundPrefix(userId, workflowId) })) {
    if (query.queryKey.length !== 4) continue;
    if ((query.state.data as { lane?: string | null } | undefined)?.lane === name) {
      ids.add(String(query.queryKey[3]));
    }
  }
  return ids;
}

/** True when a cached run detail or row query belongs to the deleted lane or its collected run IDs. */
function matchesDeletedRun(query: Query, name: string, deletedRunIds: ReadonlySet<string>): boolean {
  const runId = query.queryKey[3];
  return (
    (typeof runId === "string" && deletedRunIds.has(runId))
    || (query.state.data as { lane?: string } | undefined)?.lane === name
  );
}

/** Drop every cached read affected by deleting *name* from *workflowId* and invalidate workflow caches. */
export async function dropDeletedLaneCaches(
  queryClient: QueryClient,
  userId: string,
  workflowId: string,
  name: string,
  options: DropDeletedLaneOptions = {},
): Promise<void> {
  const { refetchType } = options;
  const deletedRunIds = collectDeletedRunIds(queryClient, userId, workflowId, name);
  const deletedRoundIds = collectDeletedRoundIds(queryClient, userId, workflowId, name);

  queryClient.setQueryData<WorkflowLane[]>(workflowKeys.lanes(userId, workflowId), (rows) =>
    rows?.filter((row) => row.name !== name),
  );
  queryClient.setQueryData<InfiniteData<WorkflowRunPage>>(
    workflowKeys.runs(userId, workflowId),
    (data) =>
      data && {
        ...data,
        pages: data.pages.map((page) => ({
          ...page,
          runs: page.runs.filter((run) => run.lane !== name),
        })),
      },
  );
  queryClient.removeQueries({ queryKey: workflowKeys.runs(userId, workflowId, name), exact: true });
  queryClient.removeQueries({
    queryKey: workflowKeys.runPrefix(userId, workflowId),
    predicate: (query) => matchesDeletedRun(query, name, deletedRunIds),
  });
  queryClient.removeQueries({
    queryKey: workflowKeys.runRowPrefix(userId, workflowId),
    predicate: (query) => matchesDeletedRun(query, name, deletedRunIds),
  });
  queryClient.setQueryData<WorkflowDatabases>(refinementKeys.database(userId, workflowId), (data) => {
    if (!data?.connections) return data;
    const connections = data.connections.filter((connection) => connection.lane !== name);
    return { ...data, is_set: connections.length > 0, connections };
  });
  queryClient.setQueriesData<InfiniteData<WorkflowEventPage>>(
    { queryKey: refinementKeys.events(userId, workflowId) },
    (data) =>
      data && {
        ...data,
        pages: data.pages.map((page) => ({
          ...page,
          events: page.events.filter((event) => event.run.lane !== name),
        })),
      },
  );
  queryClient.setQueryData<CustomRefinements>(refinementKeys.custom(userId, workflowId), (data) =>
    data && { ...data, rows: data.rows.filter((row) => row.lane !== name) },
  );
  queryClient.removeQueries({ queryKey: [...refinementKeys.custom(userId, workflowId), "earlier"] });
  if (name) {
    queryClient.removeQueries({ queryKey: [...refinementKeys.settings(userId, workflowId), name], exact: true });
    queryClient.removeQueries({ queryKey: [...refinementKeys.credentials(userId, workflowId), name], exact: true });
  }
  queryClient.removeQueries({
    queryKey: refinementKeys.roundPrefix(userId, workflowId),
    predicate: (query) => typeof query.queryKey[3] === "string" && deletedRoundIds.has(query.queryKey[3]),
  });
  queryClient.removeQueries({
    queryKey: refinementKeys.evalFormPrefix(userId, workflowId),
    predicate: (query) => typeof query.queryKey[3] === "string" && deletedRoundIds.has(query.queryKey[3]),
  });

  // Skip mounted lane-page ancestor updates while redirecting so child lane hooks do not refetch.
  if (refetchType !== "none") {
    queryClient.setQueryData<TraceFolderDetail>(traceKeys.folder(userId, workflowId), (folder) => {
      const links = folder?.refinement?.lane_repositories;
      if (!folder?.refinement || !links?.has(name)) return folder;
      const next = new Map(links);
      next.delete(name);
      return { ...folder, refinement: { ...folder.refinement, lane_repositories: next } };
    });
    queryClient.setQueryData<WorkflowRecords>(refinementKeys.workflow(userId, workflowId), (records) =>
      records && {
        ...records,
        lanes: records.lanes.filter((lane) => lane.name !== name),
        runs: records.runs?.filter((run) => run.lane !== name) ?? null,
        rounds: records.rounds?.filter((round) => round.lane !== name) ?? null,
        tracker: records.tracker?.filter((entry) => !deletedRoundIds.has(entry.round)) ?? null,
      },
    );
  }

  const invalidation = refetchType === undefined ? {} : { refetchType };
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: workflowKeys.lanes(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: workflowKeys.runs(userId, workflowId), exact: true, ...invalidation }),
    queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.list(userId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.events(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.database(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.roundPrefix(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.evalFormPrefix(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.custom(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementCardsKey(userId), ...invalidation }),
  ]);
}

/** Delete a lane: on success drop its cached reads, invalidate the affected pages and run *onDeleted*. */
export function useWorkflowLaneDeletion(
  userId: string,
  workflowId: string,
  name: string,
  onDeleted?: () => void,
): WorkflowLaneDeletion {
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** Run the delete, drop the lane from cached lists on success and restore on a refusal. */
  async function confirm(): Promise<void> {
    if (deleting) return;
    setConfirming(false);
    setDeleting(true);
    setError(null);
    try {
      await deleteWorkflowLane(workflowId, name);
      if (onDeleted) {
        // The lane page navigates away before any mounted lane read can refetch it.
        onDeleted();
        await dropDeletedLaneCaches(queryClient, userId, workflowId, name, { refetchType: "none" });
        return;
      }
      await dropDeletedLaneCaches(queryClient, userId, workflowId, name);
      setDeleting(false);
    } catch (cause) {
      setDeleting(false);
      setError(errorText(cause, "Could not delete lane."));
    }
  }

  /** Open the delete confirmation. */
  function ask() {
    setError(null);
    setConfirming(true);
  }

  /** Close the confirmation without deleting. */
  function keep() {
    setError(null);
    setConfirming(false);
  }

  return { confirming, deleting, error, ask, keep, confirm };
}

/** Owner-only lane actions menu with inline danger confirmation, busy status and error alert. */
export function WorkflowLaneDeleteMenu({
  deletion,
  name,
  serviceOn,
  part = "all",
}: {
  readonly deletion: WorkflowLaneDeletion;
  readonly name: string;
  readonly serviceOn: boolean;
  readonly part?: "all" | "menu" | "feedback";
}) {
  const menu = (
    <RowMenu
      label={`Actions for lane ${name}`}
      disabled={deletion.deleting}
      items={[{ label: "Delete…", tone: "danger", onSelect: deletion.ask }]}
    />
  );
  const feedback = deletion.deleting ? (
    <p role="status" className="w-full font-mono text-[11px] text-accent">
      Deleting…
    </p>
  ) : (
    <>
      {deletion.error ? (
        <p role="alert" className="w-full font-mono text-[11.5px] text-err">
          {deletion.error}
        </p>
      ) : null}
      {deletion.confirming ? (
        <div className="flex w-full flex-wrap items-center gap-2 border-t border-border-soft pt-1.5">
          <span className="font-mono text-[11px] text-warn">
            {serviceOn
              ? `Delete lane "${name}"? Its runs and the traces saved for them are deleted now, its saved lane repository link, database connection and credential overrides are removed, and any active refinement jobs for this lane are stopped now (their service records are removed about an hour after stopping). Uploaded trace groups, workflow settings and admin-collected sessions stay. Pull requests and branches stay in your repository.`
              : `Delete lane "${name}"? Its runs and the traces saved for them are deleted now, and its saved lane repository link, database connection and credential overrides are removed. Uploaded trace groups, workflow settings and admin-collected sessions stay. Pull requests and branches stay in your repository.`}
          </span>
          <Button size="sm" variant="danger" onClick={() => void deletion.confirm()}>
            Delete
          </Button>
          <Button size="sm" variant="ghost" autoFocus onClick={deletion.keep}>
            Keep
          </Button>
        </div>
      ) : null}
    </>
  );
  if (part === "menu") return menu;
  if (part === "feedback") return feedback;
  return (
    <>
      {menu}
      {feedback}
    </>
  );
}
