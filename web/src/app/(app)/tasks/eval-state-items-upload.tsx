"use client";

import { useQueryClient } from "@tanstack/react-query";
import { CloudUpload, Files } from "lucide-react";
import { type DragEvent, type FormEvent, useEffect, useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { DatasetRequestError } from "@/data/dataset-client";
import { refinementKeys } from "@/data/refinement-client";
import {
  buildStateItemsArchive,
  saveStateItems,
  STATE_ITEM_NOTES_FILENAME,
  type StagedStateItemFile,
  validateAndStageStateItemFile,
  validateStateItemId,
  validateStateItemNotes,
} from "@/data/state-items-client";
import { cn, formatBytes } from "@/lib/utils";

import { artifactWriteFailure } from "./eval-artifact-write";

interface DroppedEntryLike {
  readonly isDirectory?: boolean;
  readonly name?: string;
}

interface DataTransferItemLike {
  readonly kind?: string;
  webkitGetAsEntry?: () => DroppedEntryLike | null;
  getAsFile?: () => File | null;
}

interface FrozenSaveAttempt {
  readonly itemId: string;
  readonly requestId: string;
  readonly archive: Blob;
}

interface UploadFailureState {
  readonly message: string;
  readonly retryable: boolean;
  readonly conflictItemId?: string;
}

/** Extract plain files from a browser drop event and refuse dropped folders cleanly. */
function readDroppedPlainFiles(dataTransfer: DataTransfer): { files: File[]; errors: string[] } {
  const files: File[] = [];
  const errors: string[] = [];
  const items = Array.from(dataTransfer.items ?? []) as DataTransferItemLike[];
  if (items.length > 0) {
    for (const item of items) {
      if (item.kind !== undefined && item.kind !== "file") continue;
      const entry = typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null;
      if (entry?.isDirectory) {
        errors.push(`"${entry.name || "Folder"}" is a directory. Drop plain .json, .csv, .sql, or .txt files instead.`);
        continue;
      }
      const file = typeof item.getAsFile === "function" ? item.getAsFile() : null;
      if (file) files.push(file);
    }
    return { files, errors };
  }
  for (const file of Array.from(dataTransfer.files ?? [])) {
    files.push(file);
  }
  return { files, errors };
}

/** Map a manual state-items save failure to actionable copy without implying overwrite. */
function describeStateItemsSaveError(error: Error, itemId: string): UploadFailureState {
  if (error instanceof DatasetRequestError) {
    if (error.status === 401) {
      return { message: "Sign in to save manual state items.", retryable: false };
    }
    if (error.status === 403) {
      return { message: "A signed-in browser session is required to save manual state items.", retryable: false };
    }
    if (error.status === 404) {
      return { message: "Refinement is not configured or manual state item uploads are unavailable.", retryable: false };
    }
    if (error.status === 409) {
      if (error.message === "request_conflict") {
        return {
          message: "This request conflicts with an earlier save. Review the existing item or choose a new ID.",
          retryable: false,
          conflictItemId: itemId,
        };
      }
      return {
        message: "This item ID may already exist with different contents. Open the existing item or choose a new ID.",
        retryable: false,
        conflictItemId: itemId,
      };
    }
    if (error.status === 413) {
      return {
        message: "Archive exceeds the upload limit (16 MiB compressed, 32 MiB expanded, 1 MiB JSON, 2 MiB CSV/SQL/TXT).",
        retryable: false,
      };
    }
    if (error.status === 422) {
      return {
        message:
          "Archive was rejected. Confirm all files are UTF-8 .json, .csv, .sql, or .txt with plain ASCII names, unique JSON keys, no executable scripts, and no detected secrets.",
        retryable: false,
      };
    }
  }
  const classified = artifactWriteFailure(error);
  return { message: classified.message, retryable: classified.recovery === "retry" };
}

/** Drag-and-drop and multi-file upload panel for owner-reviewed manual state items. */
export function EvalStateItemsUpload({
  userId,
  onSaved,
}: {
  readonly userId: string;
  readonly onSaved: (saved: { readonly section: "state-items"; readonly id: string }) => void;
}) {
  const queryClient = useQueryClient();
  const itemIdInputId = useId();
  const itemIdErrorId = useId();
  const notesInputId = useId();
  const notesErrorId = useId();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const chooseButtonRef = useRef<HTMLButtonElement>(null);
  const removeButtonRefs = useRef(new Map<string, HTMLButtonElement>());
  const submittingRef = useRef(false);
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const stageGenRef = useRef(0);

  const [itemId, setItemId] = useState("");
  const [itemIdTouched, setItemIdTouched] = useState(false);
  const [notes, setNotes] = useState("");
  const [files, setFiles] = useState<readonly StagedStateItemFile[]>([]);
  const [reviewedRedacted, setReviewedRedacted] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [staging, setStaging] = useState(false);
  const [saving, setSaving] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [stageError, setStageError] = useState<string | null>(null);
  const [saveFailure, setSaveFailure] = useState<UploadFailureState | null>(null);
  const [frozenAttempt, setFrozenAttempt] = useState<FrozenSaveAttempt | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const idError = validateStateItemId(itemId);
  const showIdError = itemIdTouched || itemId.length > 0 ? idError : null;
  const hasStagedNotesFile = files.some((entry) => entry.name.toLowerCase() === STATE_ITEM_NOTES_FILENAME);
  const notesError = validateStateItemNotes(notes, hasStagedNotesFile);
  const hasContent = files.length > 0 || notes.trim().length > 0;
  const busy = staging || saving;
  const canSubmit = !busy && !idError && !notesError && hasContent && reviewedRedacted;

  /** Clear any frozen retry payload when the user changes inputs after a failed attempt. */
  function invalidateFrozenAttempt() {
    setFrozenAttempt(null);
    setSaveFailure(null);
  }

  /** Validate and hash dropped or picked fixture files locally without uploading. */
  async function stagePlainFiles(incoming: readonly File[], initialErrors: readonly string[] = []) {
    if (submittingRef.current) return;
    const errors = [...initialErrors];
    if (incoming.length === 0) {
      if (errors.length > 0) setStageError(errors.join(" "));
      return;
    }
    const gen = (stageGenRef.current += 1);
    setStaging(true);
    setStageError(null);
    setStatusMessage(`Checking ${incoming.length} ${incoming.length === 1 ? "file" : "files"}…`);
    const existingNames = new Set(files.map((entry) => entry.name.toLowerCase()));
    const accepted: StagedStateItemFile[] = [];

    for (const file of incoming) {
      const lowered = file.name.toLowerCase();
      if (existingNames.has(lowered)) {
        errors.push(`"${file.name}" is already staged.`);
        continue;
      }
      try {
        const staged = await validateAndStageStateItemFile(file);
        existingNames.add(staged.name.toLowerCase());
        accepted.push(staged);
      } catch (cause) {
        errors.push(cause instanceof Error ? cause.message : `Could not stage "${file.name}".`);
      }
    }

    if (!mountedRef.current || stageGenRef.current !== gen) return;
    setStaging(false);
    if (accepted.length > 0) {
      invalidateFrozenAttempt();
      setFiles((current) => [...current, ...accepted]);
      setReviewedRedacted(false);
      setStatusMessage(
        `Staged ${accepted.length} ${accepted.length === 1 ? "file" : "files"} locally. Review and choose Save items to upload.`,
      );
    } else {
      setStatusMessage(null);
    }
    setStageError(errors.length > 0 ? errors.join(" ") : null);
  }

  /** Handle drag-and-drop onto the manual-items upload region. */
  function handleDrop(event: DragEvent<HTMLElement>) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    const { files: dropped, errors } = readDroppedPlainFiles(event.dataTransfer);
    void stagePlainFiles(dropped, errors);
  }

  /** Remove one staged file and restore focus to a neighboring control. */
  function removeStagedFile(index: number) {
    if (busy) return;
    invalidateFrozenAttempt();
    const removed = files[index];
    if (!removed) return;
    const next = files.filter((_, currentIndex) => currentIndex !== index);
    setFiles(next);
    setReviewedRedacted(false);
    setStageError(null);
    setStatusMessage(`Removed ${removed.name}.`);
    const nextFocusPath = next[index]?.path ?? next[index - 1]?.path;
    queueMicrotask(() => {
      if (nextFocusPath) removeButtonRefs.current.get(nextFocusPath)?.focus();
      else chooseButtonRef.current?.focus();
    });
  }

  /** Reset all staged files, fields and failure state. */
  function clearForm() {
    if (saving) return;
    stageGenRef.current += 1;
    setStaging(false);
    setItemId("");
    setItemIdTouched(false);
    setNotes("");
    setFiles([]);
    setReviewedRedacted(false);
    setStageError(null);
    setStatusMessage("Cleared staged manual items.");
    invalidateFrozenAttempt();
  }

  /** Dispatch one frozen tar.gz archive and update selection on a verified receipt. */
  async function dispatchAttempt(attempt: FrozenSaveAttempt) {
    const controller = new AbortController();
    abortRef.current = controller;
    setSaving(true);
    setSaveFailure(null);
    setStatusMessage("Uploading manual state items…");
    try {
      const receipt = await saveStateItems(attempt.itemId, attempt.requestId, attempt.archive, controller.signal);
      if (!mountedRef.current) return;
      setItemId("");
      setItemIdTouched(false);
      setNotes("");
      setFiles([]);
      setReviewedRedacted(false);
      setStageError(null);
      setFrozenAttempt(null);
      setSaveFailure(null);
      setStatusMessage(`Saved ${receipt.id} (revision ${receipt.revision.slice(0, 12)}).`);
      void queryClient.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
      onSaved({ section: "state-items", id: receipt.id });
    } catch (cause) {
      if (!mountedRef.current) return;
      if (cause && typeof cause === "object" && "name" in cause && cause.name === "AbortError") return;
      const failure = describeStateItemsSaveError(
        cause instanceof Error ? cause : new Error("Could not save manual state items."),
        attempt.itemId,
      );
      setSaveFailure(failure);
      setFrozenAttempt(failure.retryable ? attempt : null);
      setStatusMessage(null);
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      submittingRef.current = false;
      if (mountedRef.current) setSaving(false);
    }
  }

  /** Build the archive (or reuse a frozen retry attempt) and submit once. */
  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setItemIdTouched(true);
    if (submittingRef.current || !canSubmit) return;
    submittingRef.current = true;

    if (frozenAttempt) {
      await dispatchAttempt(frozenAttempt);
      return;
    }

    setSaving(true);
    setSaveFailure(null);
    setStageError(null);
    setStatusMessage("Packing manual state items archive…");
    try {
      const built = await buildStateItemsArchive({
        itemId,
        files,
        notes,
        reviewedRedacted,
      });
      if (!mountedRef.current) {
        submittingRef.current = false;
        return;
      }
      const attempt: FrozenSaveAttempt = {
        itemId: built.manifest.id,
        requestId: crypto.randomUUID(),
        archive: built.archive,
      };
      setFrozenAttempt(attempt);
      await dispatchAttempt(attempt);
    } catch (cause) {
      submittingRef.current = false;
      if (!mountedRef.current) return;
      setSaving(false);
      setStatusMessage(null);
      setStageError(cause instanceof Error ? cause.message : "Could not package manual state items.");
    }
  }

  return (
    <section
      aria-label="Upload manual state items"
      onDragOver={(event) => {
        event.preventDefault();
        if (!busy) setDragging(true);
      }}
      onDragLeave={(event) => {
        if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return;
        setDragging(false);
      }}
      onDrop={handleDrop}
      className="surface-card grid min-w-0 max-w-4xl gap-4 p-4 sm:p-5"
    >
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 className="text-[14px] font-semibold text-text">Manual state items</h2>
          <Chip tone="accent">Browse & pull only</Chip>
        </div>
        {hasContent || itemId.length > 0 ? (
          <Button type="button" variant="ghost" size="sm" disabled={saving} onClick={clearForm}>
            Clear
          </Button>
        ) : null}
      </div>

      <form className="grid min-w-0 gap-4" onSubmit={(event) => void handleSubmit(event)} noValidate>
        <div
          className={cn(
            "flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed px-4 py-5 text-center transition-colors",
            dragging ? "border-accent bg-accent-dim" : "border-field-border",
          )}
        >
          <span className="flex items-center justify-center gap-2 text-[13px] font-medium text-text">
            <CloudUpload aria-hidden size={18} className="shrink-0 text-muted" />
            Drop reviewed .json, .csv, .sql, or .txt files here
          </span>
          <span className="font-mono text-[11px] text-faint">
            Up to 1 MiB per .json, 2 MiB per .csv/.sql/.txt, 16 MiB compressed.
          </span>
          <Button
            ref={chooseButtonRef}
            type="button"
            variant="secondary"
            disabled={busy}
            onClick={() => fileInputRef.current?.click()}
          >
            <Files aria-hidden size={14} /> Choose fixture files
          </Button>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            accept=".json,.csv,.sql,.txt"
            aria-label="Fixture files input"
            className="sr-only"
            disabled={busy}
            onChange={(event) => {
              const picked = Array.from(event.target.files ?? []);
              event.target.value = "";
              void stagePlainFiles(picked);
            }}
          />
        </div>

        <div className="grid min-w-0 gap-3 sm:grid-cols-2">
          <div className="grid min-w-0 content-start gap-1">
            <label htmlFor={itemIdInputId} className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">
              Item ID
            </label>
            <input
              id={itemIdInputId}
              type="text"
              className="input w-full min-w-0 font-mono text-[12px]"
              placeholder="e.g. checkout-csv-fixture"
              disabled={saving}
              value={itemId}
              aria-invalid={showIdError ? "true" : undefined}
              aria-describedby={showIdError ? itemIdErrorId : undefined}
              onBlur={() => setItemIdTouched(true)}
              onChange={(event) => {
                setItemId(event.target.value);
                invalidateFrozenAttempt();
              }}
            />
            {showIdError ? (
              <p id={itemIdErrorId} role="alert" className="text-[12px] text-err">
                {showIdError}
              </p>
            ) : null}
          </div>

          <div className="grid min-w-0 content-start gap-1">
            <label htmlFor={notesInputId} className="font-mono text-[10.5px] uppercase tracking-[0.06em] text-faint">
              Notes (optional, saved as items/notes.txt)
            </label>
            <textarea
              id={notesInputId}
              rows={2}
              className="input w-full min-w-0 text-[12px]"
              placeholder="Context for pulling or inspecting these fixtures"
              disabled={saving}
              value={notes}
              aria-invalid={notesError ? "true" : undefined}
              aria-describedby={notesError ? notesErrorId : undefined}
              onChange={(event) => {
                setNotes(event.target.value);
                setReviewedRedacted(false);
                invalidateFrozenAttempt();
              }}
            />
            {notesError ? (
              <p id={notesErrorId} role="alert" className="text-[12px] text-err">
                {notesError}
              </p>
            ) : null}
          </div>
        </div>

        {files.length > 0 ? (
          <div className="grid min-w-0 gap-2">
            <h3 className="font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">
              Staged files ({files.length})
            </h3>
            <TileGrid as="ul" aria-label="Staged fixture files">
              {files.map((item, index) => (
                <Tile as="li" key={item.path} className="gap-1.5 p-3">
                  <div className="flex min-w-0 items-start justify-between gap-2">
                    <span className="min-w-0 break-all font-mono text-[11.5px] text-text">{item.path}</span>
                    <Button
                      ref={(node) => {
                        if (node) removeButtonRefs.current.set(item.path, node);
                        else removeButtonRefs.current.delete(item.path);
                      }}
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={busy}
                      aria-label={`Remove ${item.name}`}
                      onClick={() => removeStagedFile(index)}
                    >
                      Remove
                    </Button>
                  </div>
                  <div className="flex min-w-0 flex-wrap items-center gap-x-2 font-mono text-[10.5px] text-faint">
                    <span>{formatBytes(item.bytes)}</span>
                    <span title={item.sha256}>sha256:{item.sha256.slice(0, 12)}</span>
                  </div>
                </Tile>
              ))}
            </TileGrid>
          </div>
        ) : null}

        <label className="flex min-w-0 items-start gap-2 text-[12.5px] text-text">
          <input
            type="checkbox"
            className="mt-0.5 h-4 w-4 shrink-0 rounded border-field-border accent-accent"
            disabled={saving}
            checked={reviewedRedacted}
            onChange={(event) => {
              setReviewedRedacted(event.target.checked);
              invalidateFrozenAttempt();
            }}
          />
          <span className="min-w-0 break-words">
            Reviewed locally for secrets (stored as owner-reviewed fixtures, not automatically sanitized or runnable)
          </span>
        </label>

        {stageError ? (
          <p role="alert" className="text-[12.5px] text-err">
            {stageError}
          </p>
        ) : null}

        {saveFailure ? (
          <div role="alert" className="flex min-w-0 flex-wrap items-center gap-2 text-[12.5px] text-err">
            <span className="min-w-0 break-words">{saveFailure.message}</span>
            {saveFailure.conflictItemId ? (
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => onSaved({ section: "state-items", id: saveFailure.conflictItemId! })}
              >
                Open existing item
              </Button>
            ) : null}
          </div>
        ) : null}

        {statusMessage ? (
          <p role="status" className={cn("font-mono text-[11.5px]", busy ? "text-accent" : "text-ok")}>
            {statusMessage}
          </p>
        ) : null}

        <div className="flex flex-wrap items-center gap-2">
          <Button type="submit" variant="primary" disabled={!canSubmit}>
            {saving ? "Saving…" : frozenAttempt && saveFailure?.retryable ? "Retry save" : "Save items"}
          </Button>
        </div>
      </form>
    </section>
  );
}
