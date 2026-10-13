"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { RowMenu } from "@/components/ui/row-menu";
import {
  deleteDraft,
  previewDraftDeletion,
  type DraftDeletionPreview,
  type DraftListEntry,
} from "@/data/authoring-client";
import { rereadAfterDelete } from "@/data/delete-reread";
import { queryKeys } from "@/data/hooks";
import { formatRelative } from "@/lib/utils";

/** The message a failed call carries, or *fallback*. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** "1 run" or "N runs". */
function runs(count: number): string {
  return `${count} run${count === 1 ? "" : "s"}`;
}

/** What one round left behind, said so the next step is clear. */
function remainingNote(asked: DraftDeletionPreview, remaining: number, failed: number): string {
  const head = `${runs(remaining)} still to remove; the draft stays until then. `;
  if (failed > 0) return `${head}${runs(failed)} failed to delete; Delete again to retry.`;
  if (asked.later > 0) return `${head}Delete again now for the next batch.`;
  if (asked.still_running > 0) return `${head}Delete again once they finish.`;
  return `${head}Some are held back by another user's run, a share, an analysis or a public score.`;
}

/** Preview, confirm and follow-up note for deleting one draft with everything only it holds. */
export function useDraftDeletion(draftId: string) {
  const queryClient = useQueryClient();
  const [preview, setPreview] = useState<DraftDeletionPreview | null>(null);
  const [note, setNote] = useState<string>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);

  /** Counts what a confirm would delete, so the confirm can name it. */
  async function start() {
    setBusy(true);
    setError(undefined);
    setNote(undefined);
    try {
      setPreview(await previewDraftDeletion(draftId));
    } catch (failure) {
      setError(errorText(failure, "Delete preview failed"));
    } finally {
      setBusy(false);
    }
  }

  /** Deletes the previewed runs, then the draft once none is left; otherwise says what is left. */
  async function confirm() {
    if (!preview) return;
    const asked = preview;
    setBusy(true);
    setError(undefined);
    try {
      const result = await deleteDraft(draftId, asked.preview_token);
      setPreview(null);
      if (result.outcome === "deleted") {
        // The workbench's reads of a gone draft would answer 404, so they are dropped.
        queryClient.removeQueries({ queryKey: [queryKeys.draftAuthoring(draftId, "")[0], draftId] });
      } else {
        setNote(
          result.remaining > 0
            ? remainingNote(asked, result.remaining, result.failed_job_ids.length)
            : "The draft changed meanwhile and was kept; Delete again to preview it afresh.",
        );
      }
      await rereadAfterDelete(queryClient);
    } catch (failure) {
      // The confirm spends its preview token, so a refused one needs a fresh preview.
      setPreview(null);
      setError(errorText(failure, "Delete failed"));
    } finally {
      setBusy(false);
    }
  }

  return { preview, note, error, busy, start, confirm, keep: () => setPreview(null) };
}

/** The confirm a preview opens: what the draft takes with it, then Delete or Keep. */
function DraftDeleteConfirm({
  draft,
  preview,
  busy,
  onDelete,
  onKeep,
}: {
  draft: DraftListEntry;
  preview: DraftDeletionPreview;
  busy: boolean;
  onDelete: () => void;
  onKeep: () => void;
}) {
  const versions = preview.published_versions;
  return (
    <span className="flex flex-wrap items-center gap-1.5">
      <span className="font-mono text-[11px] text-muted">
        Delete {draft.org}/{draft.name} with {preview.revisions} revision
        {preview.revisions === 1 ? "" : "s"} and {runs(preview.deletable)}
        {versions.length > 0 ? `, and its private ${versions.join(", ")}` : ""}
        {preview.later > 0 ? `; ${preview.later} more in a later delete` : ""}
        {preview.still_running > 0 ? `; ${preview.still_running} still running` : ""}
        {preview.held_back > 0 ? `; ${preview.held_back} held back` : ""}?
      </span>
      <Button size="sm" variant="danger" disabled={busy} onClick={onDelete}>
        Delete draft
      </Button>
      <Button size="sm" variant="ghost" autoFocus disabled={busy} onClick={onKeep}>
        Keep
      </Button>
    </span>
  );
}

/** One draft on My tasks: its link, and for a writer a ⋯ menu holding Delete draft…. */
export function DraftCard({ draft, canDelete }: { draft: DraftListEntry; canDelete: boolean }) {
  const removal = useDraftDeletion(draft.draftId);
  return (
    <li className="relative flex flex-col gap-1">
      <Link
        href={`/tasks/drafts/${draft.draftId}`}
        className="block rounded-xl border border-border-soft bg-panel px-3 py-2.5 pr-10 transition-all hover:-translate-y-px hover:border-accent/45 hover:bg-elev"
      >
        <span className="font-mono text-[12px] text-faint">{draft.org}/</span>
        <span className="font-mono text-[12.5px] font-medium">{draft.name}</span>
        <span className="ml-2 font-mono text-[10.5px] text-faint">
          {draft.state} · {formatRelative(draft.updatedAt)}
        </span>
      </Link>
      {canDelete ? (
        <span className="absolute right-1.5 top-1.5">
          <RowMenu
            label={`Actions for ${draft.org}/${draft.name}`}
            disabled={removal.busy || removal.preview !== null}
            items={[{ label: "Delete draft…", tone: "danger", onSelect: () => void removal.start() }]}
          />
        </span>
      ) : null}
      {removal.preview ? (
        <DraftDeleteConfirm
          draft={draft}
          preview={removal.preview}
          busy={removal.busy}
          onDelete={() => void removal.confirm()}
          onKeep={removal.keep}
        />
      ) : null}
      {removal.note ? (
        <span role="status" className="font-mono text-[11px] text-muted">
          {removal.note}
        </span>
      ) : null}
      {removal.error ? (
        <span role="alert" className="font-mono text-[11px] text-err">
          {removal.error}
        </span>
      ) : null}
    </li>
  );
}
