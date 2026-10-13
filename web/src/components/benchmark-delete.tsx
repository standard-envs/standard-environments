"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  deleteCustomBenchmark,
  previewBenchmarkDeletion,
  type BenchmarkDeletionPreview,
  type CustomBenchmark,
} from "@/data/custom-benchmarks-client";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import { rereadAfterDelete } from "@/data/delete-reread";

/** Whether the delete API takes this benchmark from this caller: their own private one,
    or any one for an admin, as `benchmark_deletion.can_delete` decides for the owner. */
export function canDeleteBenchmark(benchmark: CustomBenchmark, isAdmin: boolean): boolean {
  return benchmark.visibility === "private" || isAdmin;
}

/** The message a failed call carries, or *fallback*. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** What one round left behind, said so the next step is clear. */
function remainingNote(
  asked: BenchmarkDeletionPreview,
  remaining: number,
  failed: number,
): string {
  /** "1 run" or "N runs". */
  const runs = (count: number) => `${count} run${count === 1 ? "" : "s"}`;
  const head = `${runs(remaining)} still to remove; the benchmark is archived until then. `;
  if (failed > 0) return `${head}${runs(failed)} failed to delete; Delete again to retry.`;
  if (asked.later > 0) return `${head}Delete again now for the next batch.`;
  if (asked.still_running > 0) return `${head}Delete again once they finish.`;
  return `${head}Some are held back by another user's run, a share, an analysis or a public score.`;
}

/** Preview, confirm and follow-up note for deleting one custom benchmark with its runs;
    `onDeleted` runs once the benchmark itself is gone, before the lists reread. */
export function useBenchmarkDeletion(
  userId: string,
  benchmarkId: string,
  onDeleted?: () => void,
) {
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<BenchmarkDeletionPreview | null>(null);
  const [note, setNote] = useState<string>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  /** Rereads every list a delete changes. */
  const reread = () => rereadAfterDelete(queryClient);

  /** Counts what a confirm would delete, so the confirm can name it. */
  async function start() {
    setBusy(true);
    setError(undefined);
    setNote(undefined);
    try {
      setPreview(await previewBenchmarkDeletion(benchmarkId));
    } catch (failure) {
      setError(errorText(failure, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Deletes the previewed runs, then the benchmark once none is left; returns the
      follow-up note when it stays archived for another delete, for a caller that outlives this hook. */
  async function confirm(): Promise<string | undefined> {
    if (!preview) return undefined;
    const asked = preview;
    setBusy(true);
    setError(undefined);
    try {
      const result = await deleteCustomBenchmark(benchmarkId, asked.preview_token);
      setPreview(null);
      if (result.outcome === "deleted") {
        // A deleted benchmark no longer reads, so the caller leaves before the lists reread.
        queryClient.removeQueries({ queryKey: customBenchmarkKeys.detail(userId, benchmarkId) });
        onDeleted?.();
        void reread();
        return undefined;
      }
      const left =
        result.outcome === "kept"
          ? "Its runs were deleted, but the benchmark changed meanwhile and was kept."
          : remainingNote(asked, result.remaining, result.failed_job_ids.length);
      setNote(left);
      await reread();
      // Only an archived benchmark can be deleted again; a kept one changed under the delete.
      return result.outcome === "archived" ? left : undefined;
    } catch (failure) {
      // The confirm spends its preview token, so a refused one needs a fresh preview.
      setPreview(null);
      setError(errorText(failure, "Delete failed"));
      return undefined;
    } finally {
      setBusy(false);
    }
  }

  return {
    preview,
    note,
    error,
    busy,
    start,
    confirm,
    keep: () => setPreview(null),
    clearError: () => setError(undefined),
  };
}

/** The confirm a preview opens: what goes now and later, then Delete or Keep. */
export function BenchmarkDeleteConfirm({
  preview,
  busy,
  onDelete,
  onKeep,
}: {
  preview: BenchmarkDeletionPreview;
  busy: boolean;
  onDelete: () => void;
  onKeep: () => void;
}) {
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      <span className="font-mono text-[11px] text-muted">
        Delete it and {preview.deletable} run{preview.deletable === 1 ? "" : "s"}
        {preview.later > 0 ? `; ${preview.later} more in a later delete` : ""}
        {preview.still_running > 0 ? `; ${preview.still_running} still running` : ""}
        {preview.held_back > 0 ? `; ${preview.held_back} held back` : ""}?
      </span>
      <Button size="sm" variant="danger" disabled={busy} onClick={onDelete}>
        Delete
      </Button>
      <Button size="sm" variant="ghost" autoFocus disabled={busy} onClick={onKeep}>
        Keep
      </Button>
    </span>
  );
}
