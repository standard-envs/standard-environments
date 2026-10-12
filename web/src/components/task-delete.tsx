"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import {
  CustomBenchmarkRequestError,
  deleteTask,
  previewTaskDeletion,
  type TaskDeletionPreview,
} from "@/data/custom-benchmarks-client";
import type { CorpusTask } from "@/data/dataset-client";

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

/** A task row's ⋯ menu holding Delete task…; the row shows the preview and confirm in place,
    and `onDeleted` hears of a version that is gone so the page can drop it from a selection. */
export function TaskDeleteMenu({
  task,
  onDeleted,
}: {
  task: CorpusTask;
  onDeleted?: (taskId: string) => void;
}) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<TaskDeletionPreview>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  // Each preview request gets a number; Keep or a newer request makes an older answer stale.
  const asking = useRef(0);

  /** Rereads every list a task delete changes. */
  function reread() {
    return Promise.all(
      ["tasks", "custom-benchmarks", "runs", "run-groups", "run-group", "repo-sources"].map((key) =>
        queryClient.invalidateQueries({ queryKey: [key] }),
      ),
    );
  }

  /** Counts what deleting this version takes with it; *failed* is kept beside the new count. */
  async function count(failed?: string) {
    const mine = ++asking.current;
    setOpen(true);
    setBusy(true);
    setPreview(undefined);
    setError(failed);
    try {
      const next = await previewTaskDeletion(task.id);
      if (mine === asking.current) setPreview(next);
    } catch (failure) {
      if (mine !== asking.current) return;
      // A 404 after a failed delete means it committed and its answer was lost: the row goes.
      if (failed && failure instanceof CustomBenchmarkRequestError && failure.status === 404) {
        setOpen(false);
        onDeleted?.(task.id);
        await reread();
        return;
      }
      setError(failed ?? errorText(failure, "Delete preview failed"));
    } finally {
      if (mine === asking.current) setBusy(false);
    }
  }

  /** Deletes the previewed version with its runs, then rereads the lists it was in. */
  async function confirm(asked: TaskDeletionPreview) {
    setBusy(true);
    setError(undefined);
    try {
      await deleteTask(task.id, asked.previewToken);
    } catch (failure) {
      // The confirm spends the preview's token, so a retry needs a fresh preview.
      await count(errorText(failure, "Delete failed"));
      return;
    }
    setOpen(false);
    setBusy(false);
    onDeleted?.(task.id);
    await reread();
  }

  if (open) {
    return (
      <TaskDeleteConfirm
        preview={preview}
        error={error}
        busy={busy}
        onDelete={(asked) => void confirm(asked)}
        onKeep={() => {
          asking.current += 1;
          setOpen(false);
          setBusy(false);
          setPreview(undefined);
          setError(undefined);
        }}
      />
    );
  }
  return (
    <RowMenu
      label={`Actions for ${task.org}/${task.name}`}
      items={[{ label: "Delete task…", tone: "danger", onSelect: () => void count() }]}
    />
  );
}
