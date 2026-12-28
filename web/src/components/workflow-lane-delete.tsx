"use client";

import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import { refinementCardsKey } from "@/data/refinement-cards-client";
import { refinementKeys } from "@/data/refinement-client";
import { traceKeys } from "@/data/traces-client";
import { deleteWorkflowLane, workflowKeys } from "@/data/workflow-runs-client";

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

// Clearing workflow-scoped detail caches lets the server remain the single source of truth
// for lane and master-round removal instead of duplicating backend filters client-side.
/** Clear workflow detail caches affected by deleting *name* and invalidate workflow queries. */
export async function dropDeletedLaneCaches(
  queryClient: QueryClient,
  userId: string,
  workflowId: string,
  name: string,
  options: DropDeletedLaneOptions = {},
): Promise<void> {
  const { refetchType } = options;
  queryClient.removeQueries({ queryKey: workflowKeys.runs(userId, workflowId, name), exact: true });
  queryClient.removeQueries({ queryKey: workflowKeys.runs(userId, workflowId), exact: true });
  queryClient.removeQueries({ queryKey: workflowKeys.runPrefix(userId, workflowId) });
  queryClient.removeQueries({ queryKey: workflowKeys.runRowPrefix(userId, workflowId) });
  if (name) {
    queryClient.removeQueries({ queryKey: [...refinementKeys.settings(userId, workflowId), name], exact: true });
    queryClient.removeQueries({ queryKey: [...refinementKeys.stagedSettings(userId, workflowId), name], exact: true });
    queryClient.removeQueries({ queryKey: [...refinementKeys.credentials(userId, workflowId), name], exact: true });
  }
  queryClient.removeQueries({ queryKey: refinementKeys.roundPrefix(userId, workflowId) });
  queryClient.removeQueries({ queryKey: refinementKeys.evalFormPrefix(userId, workflowId) });
  queryClient.removeQueries({ queryKey: refinementKeys.events(userId, workflowId) });
  queryClient.removeQueries({ queryKey: [...refinementKeys.custom(userId, workflowId), "earlier"] });

  if (refetchType === "none") {
    queryClient.removeQueries({ queryKey: workflowKeys.lanes(userId, workflowId) });
    queryClient.removeQueries({ queryKey: traceKeys.folder(userId, workflowId) });
    queryClient.removeQueries({ queryKey: refinementKeys.workflow(userId, workflowId) });
    queryClient.removeQueries({ queryKey: refinementKeys.database(userId, workflowId) });
    queryClient.removeQueries({ queryKey: refinementKeys.custom(userId, workflowId) });
  }

  const invalidation = refetchType === undefined ? {} : { refetchType };
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: workflowKeys.lanes(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: workflowKeys.runs(userId, workflowId), exact: true, ...invalidation }),
    queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.list(userId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.workflow(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.settings(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.stagedSettings(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.events(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.credentials(userId, workflowId), ...invalidation }),
    queryClient.invalidateQueries({ queryKey: refinementKeys.database(userId, workflowId), ...invalidation }),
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
