"use client";

import { useQueryClient } from "@tanstack/react-query";
import { CloudUpload, FolderOpen } from "lucide-react";
import { type DragEvent, useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { DatasetRequestError } from "@/data/dataset-client";
import { evalArtifactPullCommand, refinementKeys } from "@/data/refinement-client";
import {
  cancelStatePackUpload,
  type PickedStatePackFile,
  type StagedStatePack,
  type StatePackHashProgress,
  type StatePackSaveReceipt,
  StatePackStagedMismatchError,
  StatePackStorageError,
  type StatePackTransferProgress,
  StatePackUploadIncompleteError,
  type StatePackUploadSessionRef,
  uploadStagedStatePack,
  validateAndStageStatePackFolder,
} from "@/data/state-pack-client";
import { cn, formatBytes } from "@/lib/utils";

import { artifactWriteFailure } from "./eval-artifact-write";

/** Minimal browser `FileSystemEntry` shape returned by `DataTransferItem.webkitGetAsEntry`. */
interface DroppedEntry {
  readonly isFile: boolean;
  readonly isDirectory: boolean;
  readonly fullPath: string;
  file?: (success: (file: File) => void, error?: (err: unknown) => void) => void;
  createReader?: () => { readEntries: (success: (entries: DroppedEntry[]) => void, error?: (err: unknown) => void) => void };
}

/** Minimal `DataTransferItem` extension carrying `webkitGetAsEntry` and `getAsFile`. */
interface EntryTransferItem {
  readonly kind?: string;
  webkitGetAsEntry?: () => DroppedEntry | null;
  getAsFile?: () => File | null;
}

type CapturedDropItem =
  | { readonly kind: "entry"; readonly entry: DroppedEntry }
  | { readonly kind: "file"; readonly picked: PickedStatePackFile };

interface UploadFailureState {
  readonly message: string;
  readonly retryable: boolean;
  readonly resetSession: boolean;
  readonly conflictPackId?: string;
}

interface CompletedUploadState {
  readonly receipt: StatePackSaveReceipt;
  readonly uploadedCount: number;
  readonly skippedCount: number;
}

interface UploadLifecycle {
  gen: number;
  controller: AbortController | null;
  session: StatePackUploadSessionRef | null;
  packId: string | null;
}

/** Recursively read all directory batches from one dropped entry into `{ path, file }` records. */
async function collectEntryFiles(entry: DroppedEntry, out: PickedStatePackFile[]): Promise<void> {
  if (entry.isFile && entry.file) {
    const file = await new Promise<File>((resolve, reject) => entry.file!(resolve, reject));
    out.push({ path: entry.fullPath.replace(/^\/+/, "") || file.name, file });
    return;
  }
  if (!entry.isDirectory || !entry.createReader) return;
  const reader = entry.createReader();
  while (true) {
    const batch = await new Promise<DroppedEntry[]>((resolve, reject) => reader.readEntries(resolve, reject));
    if (batch.length === 0) break;
    for (const child of batch) await collectEntryFiles(child, out);
  }
}

/** Snapshot every dropped entry synchronously before awaiting filesystem reads. */
function captureDroppedItems(dataTransfer: DataTransfer): CapturedDropItem[] {
  const items = (Array.from(dataTransfer.items ?? []) as EntryTransferItem[]).filter(
    (item) => item.kind === undefined || item.kind === "file",
  );
  if (items.length > 0) {
    return items.map((item) => {
      const entry = typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null;
      if (entry) return { kind: "entry", entry };
      const file = typeof item.getAsFile === "function" ? item.getAsFile() : null;
      if (file) return { kind: "file", picked: { path: file.webkitRelativePath || file.name, file } };
      throw new Error("Could not read one of the dropped items; choose the State Pack folder instead.");
    });
  }
  return Array.from(dataTransfer.files ?? [], (file) => ({ kind: "file", picked: { path: file.webkitRelativePath || file.name, file } }));
}

/** Read all files from a synchronously captured drop snapshot across full directory batches. */
async function readCapturedItems(captured: readonly CapturedDropItem[]): Promise<PickedStatePackFile[]> {
  const out: PickedStatePackFile[] = [];
  for (const item of captured) {
    if (item.kind === "entry") await collectEntryFiles(item.entry, out);
    else out.push(item.picked);
  }
  return out;
}

/** Map a direct State Pack upload failure to actionable recovery state without implying overwrite. */
function describePackUploadError(error: Error, packId: string): UploadFailureState {
  if (error instanceof StatePackStorageError) return { message: error.message, retryable: true, resetSession: false };
  if (error instanceof StatePackStagedMismatchError) return { message: error.message, retryable: true, resetSession: true };
  if (error instanceof StatePackUploadIncompleteError) {
    const count = error.needed.length;
    return {
      message: `${count} ${count === 1 ? "file is" : "files are"} still missing in staging storage. Retry upload to transfer the remaining files.`,
      retryable: true,
      resetSession: false,
    };
  }
  if (error instanceof DatasetRequestError) {
    if (error.status === 401) return { message: "Sign in to upload State Packs.", retryable: false, resetSession: false };
    if (error.status === 403) return { message: "Upload access was refused. Confirm you are signed in with upload permission and try again.", retryable: false, resetSession: false };
    if (error.status === 404) return { message: "Direct State Pack upload is not available on this server.", retryable: false, resetSession: true };
    if (error.status === 409) {
      if (error.message === "upload_incomplete") return { message: "Some files are still missing in staging storage. Retry upload to transfer the remaining files.", retryable: true, resetSession: false };
      if (error.message === "upload_expired") return { message: "Upload session expired before completion. Start a new upload to continue.", retryable: true, resetSession: true };
      if (error.message === "artifact_unavailable") return { message: "This State Pack is temporarily unavailable. Retry upload shortly.", retryable: true, resetSession: false };
      if (error.message === "artifact_in_use") return { message: "This State Pack is currently in use. Try again shortly.", retryable: true, resetSession: false };
      if (error.message === "artifact_conflict") {
        return { message: `State Pack "${packId}" already exists with different contents. Open the existing pack instead of overwriting.`, retryable: false, resetSession: true, conflictPackId: packId };
      }
      if (error.message === "request_conflict") {
        return { message: "This upload request conflicts with an earlier session. Start a new upload or open the existing pack.", retryable: true, resetSession: true, conflictPackId: packId };
      }
    }
    if (error.status === 413) return { message: "State Pack manifest exceeds the 1 MiB metadata limit.", retryable: false, resetSession: true };
    if (error.status === 422) return { message: "State Pack manifest or staged files were rejected. Re-check state-pack.json and folder contents.", retryable: false, resetSession: true };
  }
  const classified = artifactWriteFailure(error);
  return { message: classified.message, retryable: classified.recovery === "retry", resetSession: false };
}

/** Format active transfer progress for screen readers and tabular status display. */
function formatTransferStatus(progress: StatePackTransferProgress): string {
  if (progress.phase === "opening") return "Opening State Pack upload session…";
  if (progress.phase === "finalizing") return "Verifying staged files and finalizing State Pack…";
  const reusedPart = progress.skippedFiles > 0 ? ` (${progress.skippedFiles} ${progress.skippedFiles === 1 ? "file" : "files"} reused)` : "";
  const pathPart = progress.currentPath ? ` · ${progress.currentPath}` : "";
  return `Uploading ${progress.completedFiles} of ${progress.totalFiles} missing ${progress.totalFiles === 1 ? "file" : "files"}${reusedPart}${pathPart}`;
}

/** One compact key-value row in the staged pack review tile. */
function PackMetaRow({ label, value }: { readonly label: string; readonly value: string }) {
  return (
    <div className="flex min-w-0 justify-between gap-2">
      <dt className="font-mono text-[10.5px] uppercase text-faint">{label}</dt>
      <dd className="min-w-0 break-all font-mono text-[11.5px] tabular-nums text-text">{value}</dd>
    </div>
  );
}

/** Drop zone and directory picker for uploading a complete sanitized State Pack folder directly to GCS. */
export function EvalStatePackUpload({
  userId,
  onSaved,
}: {
  readonly userId: string;
  readonly onSaved: (saved: { readonly section: "state-packs"; readonly id: string }) => void;
}) {
  const queryClient = useQueryClient();
  const folderInputRef = useRef<HTMLInputElement>(null);
  const mountedRef = useRef(true);
  const lifecycleRef = useRef<UploadLifecycle>({ gen: 0, controller: null, session: null, packId: null });

  const [dragging, setDragging] = useState(false);
  const [staging, setStaging] = useState(false);
  const [hashProgress, setHashProgress] = useState<StatePackHashProgress | null>(null);
  const [staged, setStaged] = useState<StagedStatePack | null>(null);
  const [stageError, setStageError] = useState<string | null>(null);
  const [transfer, setTransfer] = useState<StatePackTransferProgress | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [failure, setFailure] = useState<UploadFailureState | null>(null);
  const [completed, setCompleted] = useState<CompletedUploadState | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  /** Advance lifecycle generation, abort active work, and cancel any open server session. */
  function resetLifecycle(options: { readonly sendCancel: boolean }): {
    readonly gen: number;
    readonly openSession: StatePackUploadSessionRef | null;
    readonly packId: string | null;
  } {
    const life = lifecycleRef.current;
    life.gen += 1;
    life.controller?.abort();
    life.controller = null;
    const openSession = life.session;
    const packId = life.packId;
    life.session = null;
    life.packId = null;
    if (options.sendCancel && openSession?.uploadId && packId) {
      void cancelStatePackUpload(packId, openSession.uploadId, openSession.requestId).catch(() => {});
    }
    return { gen: life.gen, openSession, packId };
  }

  useEffect(() => {
    mountedRef.current = true;
    const life = lifecycleRef.current;
    return () => {
      mountedRef.current = false;
      life.gen += 1;
      life.controller?.abort();
      life.controller = null;
      if (life.session?.uploadId && life.packId) {
        void cancelStatePackUpload(life.packId, life.session.uploadId, life.session.requestId).catch(() => {});
      }
      life.session = null;
      life.packId = null;
    };
  }, []);

  const hashing = staging || hashProgress !== null;
  const uploading = transfer !== null;
  const busy = hashing || uploading || cancelling;

  /** Publish a verified receipt, refresh owner lists, and select the saved State Pack. */
  function finishWithReceipt(receipt: StatePackSaveReceipt, uploadedCount: number, skippedCount: number) {
    const life = lifecycleRef.current;
    life.session = null;
    life.packId = null;
    setStaged(null);
    setTransfer(null);
    setFailure(null);
    setStageError(null);
    setCompleted({ receipt, uploadedCount, skippedCount });
    setStatusMessage(`Saved ${receipt.id} (revision ${receipt.revision.slice(0, 12)}).`);
    void queryClient.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
    onSaved({ section: "state-packs", id: receipt.id });
  }

  /** Validate and stream-hash a dropped or picked State Pack folder without sending network requests. */
  async function stageFolder(picked: readonly PickedStatePackFile[], existingGen?: number) {
    const life = lifecycleRef.current;
    const runGen = existingGen ?? resetLifecycle({ sendCancel: true }).gen;
    const controller = new AbortController();
    life.controller = controller;
    setStaging(true);
    setStaged(null);
    setStageError(null);
    setFailure(null);
    setCompleted(null);
    setStatusMessage(null);
    try {
      const verified = await validateAndStageStatePackFolder(picked, {
        signal: controller.signal,
        onHashProgress: (progress) => { if (mountedRef.current && life.gen === runGen) setHashProgress(progress); },
      });
      if (!mountedRef.current || life.gen !== runGen) return;
      setStaging(false);
      setHashProgress(null);
      setStaged(verified);
      life.packId = verified.packId;
      setStatusMessage(`Verified ${verified.entries.length} ${verified.entries.length === 1 ? "file" : "files"} (${formatBytes(verified.totalBytes)}). Review below and choose Upload state pack.`);
    } catch (cause) {
      if (!mountedRef.current || life.gen !== runGen) return;
      setStaging(false);
      setHashProgress(null);
      if (cause && typeof cause === "object" && "name" in cause && cause.name === "AbortError") {
        setStatusMessage("Folder check cancelled.");
        return;
      }
      setStageError(cause instanceof Error ? cause.message : "Could not validate State Pack folder.");
    } finally {
      if (life.controller === controller) life.controller = null;
    }
  }

  /** Handle drag-and-drop synchronously capturing entries before awaiting directory traversal. */
  function handleDrop(event: DragEvent<HTMLElement>) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    let captured: CapturedDropItem[];
    try { captured = captureDroppedItems(event.dataTransfer); }
    catch (cause) {
      resetLifecycle({ sendCancel: true });
      setStaged(null);
      setStageError(cause instanceof Error ? cause.message : "Could not read dropped folder.");
      return;
    }
    const { gen: runGen } = resetLifecycle({ sendCancel: true });
    setStaging(true);
    setStaged(null);
    setStageError(null);
    setFailure(null);
    setCompleted(null);
    void readCapturedItems(captured).then(
      (picked) => { if (mountedRef.current && lifecycleRef.current.gen === runGen) void stageFolder(picked, runGen); },
      (cause: unknown) => {
        if (!mountedRef.current || lifecycleRef.current.gen !== runGen) return;
        setStaging(false);
        setStageError(cause instanceof Error ? cause.message : "Could not read dropped folder.");
      },
    );
  }

  /** Handle folder selection from the `<input webkitdirectory>` picker. */
  function handlePickedFiles(list: FileList | null) {
    if (busy || !list || list.length === 0) return;
    void stageFolder(Array.from(list, (file) => ({ path: file.webkitRelativePath || file.name, file })));
  }

  /** Start or retry direct-to-GCS transfer for the locally verified State Pack folder. */
  async function startUpload(forceFreshSession = false) {
    if (!staged || busy) return;
    const life = lifecycleRef.current;
    if (forceFreshSession) {
      resetLifecycle({ sendCancel: true });
      life.packId = staged.packId;
    } else {
      life.gen += 1;
      life.controller?.abort();
      life.packId = staged.packId;
    }
    const runGen = life.gen;
    const controller = new AbortController();
    life.controller = controller;
    setFailure(null);
    setCompleted(null);
    setStatusMessage(null);
    setTransfer({ phase: "opening", completedFiles: 0, totalFiles: 0, skippedFiles: 0 });
    try {
      const result = await uploadStagedStatePack({
        staged,
        session: life.session ?? undefined,
        signal: controller.signal,
        onSession: (nextSession) => {
          if (life.gen !== runGen) {
            if (nextSession.uploadId) {
              void cancelStatePackUpload(staged.packId, nextSession.uploadId, nextSession.requestId).catch(() => {});
            }
            return;
          }
          life.session = nextSession;
          life.packId = staged.packId;
        },
        onProgress: (nextProgress) => { if (mountedRef.current && life.gen === runGen) setTransfer(nextProgress); },
      });
      if (!mountedRef.current || life.gen !== runGen) return;
      finishWithReceipt(result.receipt, result.uploadedCount, result.skippedCount);
    } catch (cause) {
      if (!mountedRef.current || life.gen !== runGen) return;
      setTransfer(null);
      if (cause && typeof cause === "object" && "name" in cause && cause.name === "AbortError") return;
      const classified = describePackUploadError(cause instanceof Error ? cause : new Error("Could not upload State Pack."), staged.packId);
      if (classified.resetSession) life.session = null;
      setFailure(classified);
    } finally {
      if (life.controller === controller) life.controller = null;
    }
  }

  /** Abort active hashing or upload and cancel any opened server staging session. */
  async function handleCancel() {
    const { openSession, packId } = resetLifecycle({ sendCancel: false });
    const targetPackId = packId ?? staged?.packId;
    setStaging(false);
    setHashProgress(null);
    setTransfer(null);

    if (!openSession?.uploadId || !targetPackId) { setStatusMessage("Upload cancelled."); return; }
    setCancelling(true);
    setStatusMessage("Cancelling staged upload…");
    try {
      const outcome = await cancelStatePackUpload(targetPackId, openSession.uploadId, openSession.requestId);
      if (!mountedRef.current) return;
      if (outcome.kind === "receipt") { finishWithReceipt(outcome.receipt, 0, staged?.blobs.size ?? 0); return; }
      setStatusMessage("Upload cancelled.");
    } catch {
      if (mountedRef.current) setStatusMessage("Upload stopped locally. Staged files expire automatically.");
    } finally {
      if (mountedRef.current) setCancelling(false);
    }
  }

  /** Clear the staged folder, errors and completion banner. */
  function clearSelection() {
    if (busy) return;
    resetLifecycle({ sendCancel: true });
    setStaged(null);
    setStageError(null);
    setFailure(null);
    setCompleted(null);
    setStatusMessage(null);
  }

  const pullCommand = completed ? evalArtifactPullCommand("state-packs", completed.receipt.id, completed.receipt.revision) : null;
  const copyKey = completed ? `${completed.receipt.id}@${completed.receipt.revision}` : null;

  /** Copy the revision-pinned pull command to the clipboard when available. */
  async function copyPullCommand() {
    if (!pullCommand || !copyKey) return;
    setCopiedKey(null);
    try { await navigator.clipboard.writeText(pullCommand); setCopiedKey(copyKey); }
    catch { /* Clipboard may be unavailable; the code element remains selectable. */ }
  }

  return (
    <section
      aria-label="Upload state pack folder"
      onDragOver={(event) => { event.preventDefault(); if (!busy) setDragging(true); }}
      onDragLeave={(event) => { if (!(event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget))) setDragging(false); }}
      onDrop={handleDrop}
      className="surface-card grid min-w-0 max-w-4xl gap-4 p-4 sm:p-5"
    >
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 className="text-[14px] font-semibold text-text">State pack folder</h2>
          <Chip tone="accent">Browse & pull only</Chip>
        </div>
        {staged || stageError || failure || completed ? (
          <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={clearSelection}>Clear</Button>
        ) : null}
      </div>

      <div className={cn("flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed px-4 py-5 text-center transition-colors", dragging ? "border-accent bg-accent-dim" : "border-field-border")}>
        <span className="flex items-center justify-center gap-2 text-[13px] font-medium text-text">
          <CloudUpload aria-hidden size={18} className="shrink-0 text-muted" />
          Drop a complete sanitized State Pack folder here
        </span>
        <span className="font-mono text-[11px] text-faint">
          Requires root state-pack.json, initial_state/, and optional scenario/. Extract .tar.gz archives locally first.
        </span>
        <Button type="button" variant="secondary" disabled={busy} onClick={() => folderInputRef.current?.click()}>
          <FolderOpen aria-hidden size={14} /> Choose state pack folder
        </Button>
        <input
          ref={folderInputRef}
          type="file"
          aria-label="State pack folder input"
          className="sr-only"
          disabled={busy}
          // Folder pickers are not in React's input types yet.
          {...{ webkitdirectory: "", directory: "" }}
          onChange={(event) => { handlePickedFiles(event.target.files); event.target.value = ""; }}
        />
      </div>

      {hashing ? (
        <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-lg border border-border-soft bg-elev px-3 py-2">
          <p role="status" className="min-w-0 break-all font-mono text-[11.5px] tabular-nums text-accent">
            {hashProgress
              ? `Hashing ${hashProgress.filePath} (${hashProgress.fileIndex + 1} of ${hashProgress.fileCount}) · ${formatBytes(hashProgress.totalBytesRead)} / ${formatBytes(hashProgress.totalBytes)}`
              : "Reading State Pack folder…"}
          </p>
          <Button type="button" variant="ghost" size="sm" onClick={() => void handleCancel()}>Cancel</Button>
        </div>
      ) : null}

      {staged ? (
        <div className="grid min-w-0 gap-3">
          <TileGrid>
            <Tile aria-label="State pack review" className="gap-2 p-3">
              <h3 className="font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">Pack review</h3>
              <dl className="grid gap-1.5 text-[12px]">
                <PackMetaRow label="Pack ID" value={staged.packId} />
                <PackMetaRow label="Files" value={`${staged.entries.length} (${formatBytes(staged.totalBytes)})`} />
                {staged.gym ? <PackMetaRow label="Gym" value={staged.gym} /> : null}
                {staged.project ? <PackMetaRow label="Project" value={staged.project} /> : null}
              </dl>
            </Tile>

            <Tile aria-label="Sanitized review" className="gap-2 p-3">
              <h3 className="font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">Sanitized review</h3>
              <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                <Chip tone="ok">Sanitized declared</Chip>
                {staged.privacy.tier ? <Chip tone="neutral">{staged.privacy.tier}</Chip> : null}
                {staged.privacy.redacted === true ? <Chip tone="ok">Redacted</Chip> : null}
                {staged.privacy.containsDbDump ? <Chip tone="warn">Contains database dump</Chip> : null}
                {staged.privacy.excludedCount !== undefined ? <Chip tone="neutral">Excluded: {staged.privacy.excludedCount}</Chip> : null}
              </div>
            </Tile>
          </TileGrid>

          <section aria-label="Staged state pack files" className="min-w-0 overflow-hidden rounded-lg border border-border-soft">
            <div className="flex items-center justify-between gap-2 border-b border-border-soft bg-elev px-3 py-1.5">
              <h3 className="font-mono text-[10.5px] font-semibold uppercase tracking-[0.06em] text-faint">Verified files ({staged.entries.length})</h3>
              <span className="font-mono text-[10.5px] tabular-nums text-faint">{formatBytes(staged.totalBytes)}</span>
            </div>
            <ul className="max-h-56 divide-y divide-border-soft overflow-auto">
              {staged.entries.map((entry) => {
                const state = transfer?.digestStatus?.[entry.sha256];
                return (
                  <li key={entry.path} className="flex min-w-0 flex-wrap items-center justify-between gap-2 px-3 py-1.5">
                    <span className="min-w-0 break-all font-mono text-[11.5px] text-text">{entry.path}</span>
                    <span className="flex shrink-0 items-center gap-2 font-mono text-[10.5px] tabular-nums text-faint">
                      <span>{formatBytes(entry.bytes)}</span>
                      {state === "reused" && transfer?.phase !== "opening" ? <Chip tone="neutral">Skipped (reused)</Chip> : null}
                      {state === "uploading" ? <Chip tone="accent">Uploading</Chip> : null}
                      {state === "uploaded" ? <Chip tone="ok">Uploaded</Chip> : null}
                    </span>
                  </li>
                );
              })}
            </ul>
          </section>

          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" variant="primary" disabled={busy} onClick={() => void startUpload(Boolean(failure?.resetSession))}>
              {uploading ? "Uploading…" : failure?.retryable ? (failure.resetSession ? "Start new upload" : "Retry upload") : "Upload state pack"}
            </Button>
            {uploading ? (
              <Button type="button" variant="secondary" disabled={cancelling} onClick={() => void handleCancel()}>Cancel</Button>
            ) : null}
          </div>
        </div>
      ) : null}

      {transfer ? <p role="status" className="font-mono text-[11.5px] tabular-nums text-accent">{formatTransferStatus(transfer)}</p> : null}
      {stageError ? <p role="alert" className="text-[12.5px] text-err">{stageError}</p> : null}
      {failure ? (
        <div role="alert" className="flex min-w-0 flex-wrap items-center gap-2 text-[12.5px] text-err">
          <span className="min-w-0 break-words">{failure.message}</span>
          {failure.conflictPackId ? (
            <Button type="button" variant="secondary" size="sm" onClick={() => onSaved({ section: "state-packs", id: failure.conflictPackId! })}>
              Open existing pack
            </Button>
          ) : null}
        </div>
      ) : null}
      {statusMessage ? <p role="status" className={cn("font-mono text-[11.5px]", busy ? "text-accent" : "text-ok")}>{statusMessage}</p> : null}
      {completed && pullCommand ? (
        <div className="grid min-w-0 gap-2 rounded-lg border border-border-soft bg-elev px-3 py-2.5">
          <div className="flex min-w-0 flex-wrap items-center gap-2 font-mono text-[11.5px] tabular-nums text-muted">
            <span>Uploaded {completed.uploadedCount} {completed.uploadedCount === 1 ? "file" : "files"}</span>
            {completed.skippedCount > 0 ? <span>· Skipped {completed.skippedCount} reused {completed.skippedCount === 1 ? "file" : "files"}</span> : null}
          </div>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <code className="min-w-0 flex-1 break-all font-mono text-[11.5px] text-text">{pullCommand}</code>
            <Button type="button" variant="secondary" size="sm" onClick={() => void copyPullCommand()}>
              {copiedKey === copyKey ? "Copied" : "Copy command"}
            </Button>
          </div>
        </div>
      ) : null}
    </section>
  );
}
