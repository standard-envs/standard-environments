"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import {
  CustomBenchmarkRequestError,
  deleteTask,
  previewTaskDeletion,
  type TaskDeletionPreview,
} from "@/data/custom-benchmarks-client";
import type { CorpusTask } from "@/data/dataset-client";
import { rereadAfterDelete } from "@/data/delete-reread";

/** A row's delete confirm: what the version takes with it, then Delete task or Keep. */
export function TaskDeleteConfirm({
  preview,
  error,
  busy,
  onDelete,
  onKeep,
}: {
  preview?: TaskDeletionPreview;
  error?: string;
  busy: boolean;
  onDelete: (preview: TaskDeletionPreview) => void;
  onKeep: () => void;
}) {
  return (
    <span className="flex max-w-md flex-wrap items-center gap-1.5 font-mono text-[11px] text-muted">
      {preview ? (
        <span>
          Delete {preview.name} v{preview.version} with {preview.runCount}{" "}
          {preview.runCount === 1 ? "run" : "runs"} and {preview.trialCount}{" "}
          {preview.trialCount === 1 ? "trial" : "trials"} (scores included)? It comes out of{" "}
          {preview.benchmarkCount} {preview.benchmarkCount === 1 ? "benchmark" : "benchmarks"} and{" "}
          {preview.runGroupCount} run {preview.runGroupCount === 1 ? "group" : "groups"} (a group
          with only this task is deleted); a repository import brings it back while the folder is
          there.
        </span>
      ) : busy ? (
        <span>Counting what goes…</span>
      ) : null}
      {error ? (
        <span role="alert" className="text-err">
          {error}
        </span>
      ) : null}
      {preview ? (
        <Button size="sm" variant="danger" disabled={busy} onClick={() => onDelete(preview)}>
          {busy ? "Deleting…" : "Delete task"}
        </Button>
      ) : null}
      {/* Focus lands on the safe choice when a menu choice turns the row into this confirm. */}
      <Button
        size="sm"
        variant="ghost"
        autoFocus
        disabled={busy && preview !== undefined}
        onClick={onKeep}
      >
        Keep
      </Button>
    </span>
  );
}

/** The message a failed call carries, or *fallback*. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** One row's open delete: the version, its preview once counted, a failure, and whether a call is out. */
export type TaskDeletion = {
  readonly taskId: string;
  readonly preview?: TaskDeletionPreview;
  readonly error?: string;
  readonly busy: boolean;
};

/** Query-key roots whose second part is a task id, so a deleted version's reads go. */
const TASK_SCOPED = ["task", "task-preview-workspace", "launch-task", "active-run"] as const;

/** The preview, confirm and retry lifecycle of deleting one task version at a time;
    `onDeleted` runs the caller's cleanup once a version is gone. */
export function useTaskDeletion(onDeleted: (taskId: string) => Promise<unknown> | void) {
  const [deleting, setDeleting] = useState<TaskDeletion | null>(null);
  const queryClient = useQueryClient();

  /** Forgets the gone version's own reads, then runs the caller's cleanup. */
  function gone(taskId: string) {
    // Every read keyed by the version itself: page, workbench preview, launch, live run.
    for (const root of TASK_SCOPED) queryClient.removeQueries({ queryKey: [root, taskId] });
    return onDeleted(taskId);
  }

  /** Counts what deleting *taskId* removes; *failed* is a refused delete's message, kept beside it. */
  async function start(taskId: string, failed?: string) {
    const pending: TaskDeletion = { taskId, error: failed, busy: true };
    setDeleting(pending);
    /** Applies this preview's outcome only while it is still the open one: Keep or another row wins. */
    const settle = (next: TaskDeletion | null) =>
      setDeleting((current) => (current === pending ? next : current));
    try {
      settle({ taskId, preview: await previewTaskDeletion(taskId), error: failed, busy: false });
    } catch (failure) {
      // A 404 after a failed delete means it committed and its answer was lost: the row goes.
      if (failed && failure instanceof CustomBenchmarkRequestError && failure.status === 404) {
        settle(null);
        await gone(taskId);
      } else {
        settle({ taskId, error: failed ?? errorText(failure, "Delete preview failed"), busy: false });
      }
    }
  }

  /** Deletes the previewed version and its runs; a failure spends the token, so it previews again. */
  async function confirm(taskId: string, preview: TaskDeletionPreview) {
    setDeleting({ taskId, preview, busy: true });
    try {
      await deleteTask(taskId, preview.previewToken);
    } catch (failure) {
      await start(taskId, errorText(failure, "Delete failed"));
      return;
    }
    setDeleting(null);
    await gone(taskId);
  }

  return { deleting, start, confirm, keep: () => setDeleting(null) };
}

/** Whether the delete API takes this version: private ones only; unknown visibility offers none. */
export function isDeletable(task: CorpusTask): boolean {
  return task.visibility === "private";
}

/** A task row's ⋯ menu holding Delete task…; the row shows the preview and confirm in place,
    and `onDeleted` hears of a version that is gone so the page can drop it from a selection. */
export function TaskDeleteMenu({
  task,
  onDeleted,
  held = false,
}: {
  task: CorpusTask;
  onDeleted?: (taskId: string) => void;
  held?: boolean;
}) {
  const queryClient = useQueryClient();
  const removal = useTaskDeletion((taskId) => {
    onDeleted?.(taskId);
    return rereadAfterDelete(queryClient);
  });

  if (!isDeletable(task)) return null;
  if (removal.deleting) {
    return (
      <TaskDeleteConfirm
        {...removal.deleting}
        busy={removal.deleting.busy || held}
        onDelete={(preview) => void removal.confirm(task.id, preview)}
        onKeep={removal.keep}
      />
    );
  }
  return (
    <RowMenu
      label={`Actions for ${task.org}/${task.name}`}
      disabled={held}
      items={[{ label: "Delete task…", tone: "danger", onSelect: () => void removal.start(task.id) }]}
    />
  );
}
