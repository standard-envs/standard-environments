"use client";

import { useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";

import { TaskLabel } from "@/components/task-label";
import { Tile } from "@/components/ui/tile-grid";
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
import type { PersonName } from "@/data/person-names-client";
import { formatRelative } from "@/lib/utils";

import { errorText, remainingNote, runs } from "./delete-notes";

/** Preview, confirm and follow-up note for deleting one draft with everything only it holds. */
export function useDraftDeletion(draftId: string, onDeleted?: (taskIds: readonly string[]) => void) {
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
        queryClient.removeQueries({ queryKey: queryKeys.draft(draftId) });
        onDeleted?.(asked.published_task_ids);
      } else {
        setNote(
          result.remaining > 0
            ? remainingNote(
                asked,
                result.remaining,
                result.failed_job_ids.length,
                "the draft stays until then",
                // The count includes live validity gates and quality checks.
                ["run or check", "runs or checks"],
              )
            : "The draft changed meanwhile and was kept; Delete again to preview it afresh.",
        );
      }
      await rereadAfterDelete(queryClient);
    } catch (failure) {
      // The confirm spends its preview token, so a refused one needs a fresh preview.
      setPreview(null);
      setError(errorText(failure, "Delete failed"));
      // Runs are purged before the draft is admitted again, so even a refusal changed them.
      await rereadAfterDelete(queryClient);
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

/** One draft on My tasks: its link, and for a writer a ⋯ menu holding Delete draft…;
    `onDeleted` gets the published versions that went with it; `held` pauses it during a launch. */
export function DraftCard({
  draft,
  canDelete,
  onDeleted,
  held = false,
  people,
}: {
  draft: DraftListEntry;
  canDelete: boolean;
  onDeleted?: (taskIds: readonly string[]) => void;
  held?: boolean;
  /** Names for the draft's org, so a personal org reads as its person; absent until known. */
  people?: ReadonlyMap<string, PersonName>;
}) {
  const removal = useDraftDeletion(draft.draftId, onDeleted);
  return (
    <Tile as="li" data-draft-row="" className="relative gap-1 transition-all hover:-translate-y-px hover:border-accent/45">
      <Link
        href={`/tasks/drafts/${draft.draftId}`}
        className="block flex-1 rounded-[inherit] px-3 py-2.5 pr-10 hover:bg-elev"
      >
        <TaskLabel org={draft.org} name={draft.name} people={people} />
        <span className="ml-2 font-mono text-[10.5px] text-faint">
          {draft.state} · {formatRelative(draft.updatedAt)}
        </span>
      </Link>
      {canDelete ? (
        <span className="absolute right-1.5 top-1.5">
          <RowMenu
            label={`Actions for ${draft.org}/${draft.name}`}
            disabled={removal.busy || removal.preview !== null || held}
            items={[{ label: "Delete draft…", tone: "danger", onSelect: () => void removal.start() }]}
          />
        </span>
      ) : null}
      {removal.preview ? (
        <DraftDeleteConfirm
          draft={draft}
          preview={removal.preview}
          busy={removal.busy || held}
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
    </Tile>
  );
}
