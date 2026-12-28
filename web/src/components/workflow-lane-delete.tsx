"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { refinementKeys } from "@/data/refinement-client";
import { traceKeys } from "@/data/traces-client";
import {
  deleteWorkflowLane,
  workflowKeys,
  type WorkflowLane,
} from "@/data/workflow-runs-client";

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
      queryClient.setQueryData<WorkflowLane[]>(workflowKeys.lanes(userId, workflowId), (rows) =>
        rows?.filter((row) => row.name !== name),
      );
      const runsKey = workflowKeys.runs(userId, workflowId, name);
      const cached = queryClient.getQueryData<{ pages: { runs: { run_id: string }[] }[] }>(runsKey);
      const runIds = cached?.pages.flatMap((page) => page.runs.map((run) => run.run_id)) ?? [];
      /** Drop this lane's cached runs and run detail reads after a successful delete. */
      const dropRuns = () => {
        queryClient.removeQueries({ queryKey: runsKey });
        for (const runId of runIds) queryClient.removeQueries({ queryKey: workflowKeys.run(userId, workflowId, runId) });
        queryClient.removeQueries({
          queryKey: workflowKeys.runPrefix(userId, workflowId),
          predicate: (query) => (query.state.data as { lane?: string } | undefined)?.lane === name,
        });
      };
      if (onDeleted) {
        // The lane page navigates away before any mounted lane read can refetch it.
        onDeleted();
        dropRuns();
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: workflowKeys.lanes(userId, workflowId), refetchType: "none" }),
          queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, workflowId), refetchType: "none" }),
          queryClient.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId), refetchType: "none" }),
        ]);
        return;
      }
      dropRuns();
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: workflowKeys.lanes(userId, workflowId) }),
        queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, workflowId) }),
        queryClient.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId) }),
      ]);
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
              ? `Delete lane "${name}"? Its runs and the traces saved for them are deleted now, its saved lane repository link, database connection and credential overrides are removed, and any active refinement jobs for this lane are stopped and removed. Uploaded trace groups, workflow settings and admin-collected sessions stay. Pull requests and branches stay in your repository.`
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
