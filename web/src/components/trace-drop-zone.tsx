"use client";

import { useQueryClient } from "@tanstack/react-query";
import { CloudUpload, Files, FolderOpen, TriangleAlert } from "lucide-react";
import { type DragEvent, useId, useRef, useState } from "react";

import { CreditRefusalText } from "@/components/credit-refusal-text";
import { Button } from "@/components/ui/button";
import {
  traceKeys,
  uploadTraceGroup,
  type PickedTraceFile,
  type TraceFolder,
  type TraceUploadProgress,
} from "@/data/traces-client";

const NEW_FOLDER_OPTION = "__new__";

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

/** Recursively read one dropped file or directory entry into relative `{ path, file }` records. */
async function collectEntryFiles(entry: DroppedEntry, out: PickedTraceFile[]): Promise<void> {
  if (entry.isFile && entry.file) {
    const file = await new Promise<File>((resolve, reject) => {
      entry.file!(resolve, reject);
    });
    out.push({ path: entry.fullPath.replace(/^\/+/, "") || file.name, file });
    return;
  }
  if (!entry.isDirectory || !entry.createReader) return;
  const reader = entry.createReader();
  while (true) {
    const batch = await new Promise<DroppedEntry[]>((resolve, reject) => {
      reader.readEntries(resolve, reject);
    });
    if (batch.length === 0) break;
    for (const child of batch) await collectEntryFiles(child, out);
  }
}

/** Synchronously captured drop entry or fallback file before the drag data store closes. */
type CapturedDropItem =
  | { readonly kind: "entry"; readonly entry: DroppedEntry }
  | { readonly kind: "file"; readonly picked: PickedTraceFile };

/** Snapshot every dropped entry or file synchronously before awaiting filesystem reads. */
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
      throw new Error("Could not read one of the dropped items; choose the trace folder instead.");
    });
  }
  return Array.from(dataTransfer.files ?? [], (file) => ({
    kind: "file",
    picked: { path: file.webkitRelativePath || file.name, file },
  }));
}

/** Extract files from a browser drop event, traversing dropped directories when supported. */
async function readDroppedTraceFiles(dataTransfer: DataTransfer): Promise<PickedTraceFile[]> {
  const captured = captureDroppedItems(dataTransfer);
  const out: PickedTraceFile[] = [];
  for (const item of captured) {
    if (item.kind === "entry") {
      await collectEntryFiles(item.entry, out);
    } else {
      out.push(item.picked);
    }
  }
  return out;
}

/** Resolve the active folder selector value against the caller's current owned folders. */
function resolveFolderChoice(ownedFolders: readonly TraceFolder[], currentChoice: string): string {
  if (ownedFolders.length === 0) return NEW_FOLDER_OPTION;
  if (currentChoice === NEW_FOLDER_OPTION) return NEW_FOLDER_OPTION;
  if (ownedFolders.some((folder) => folder.folder_id === currentChoice)) return currentChoice;
  return ownedFolders[0]!.folder_id;
}

/** Format an active upload stage into a concise progress label. */
function progressLabel(progress: TraceUploadProgress): string {
  if (progress.phase === "hashing") return "Hashing trace files…";
  if (progress.phase === "uploading") {
    return `Uploading ${progress.completed} of ${progress.total} ${progress.total === 1 ? "file" : "files"}…`;
  }
  return "Finalizing upload…";
}

/** Drop zone for uploading one native trace group into an owned or newly named trace folder. */
export function TraceDropZone({ folders, userId }: { readonly folders: readonly TraceFolder[]; readonly userId: string }) {
  const queryClient = useQueryClient();
  const folderSelectId = useId();
  const newFolderInputId = useId();
  const labelInputId = useId();
  const filesInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const busyRef = useRef(false);

  // Only folders the caller owns accept uploads; shared folders are read-only.
  const ownedFolders = folders.filter((folder) => folder.owner_id === userId);
  const [folderChoice, setFolderChoice] = useState<string>(() => ownedFolders[0]?.folder_id ?? NEW_FOLDER_OPTION);
  const [newFolderName, setNewFolderName] = useState("");
  const [label, setLabel] = useState("");
  const [dragging, setDragging] = useState(false);
  const [reading, setReading] = useState(false);
  const [progress, setProgress] = useState<TraceUploadProgress | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const effectiveChoice = resolveFolderChoice(ownedFolders, folderChoice);
  const creatingFolder = effectiveChoice === NEW_FOLDER_OPTION;
  const busy = reading || progress !== null;

  /** Check that a new-folder destination is non-empty before reading or uploading files. */
  function readDestination(): { folderId?: string; folder?: string } | null {
    const trimmedFolder = newFolderName.trim();
    if (creatingFolder && !trimmedFolder) {
      setError("Enter a workflow name before uploading.");
      setNotice(null);
      return null;
    }
    return {
      folderId: creatingFolder ? undefined : effectiveChoice,
      folder: creatingFolder ? trimmedFolder : undefined,
    };
  }

  /** Run an upload while holding the active `busyRef` reservation, releasing it on exit. */
  async function runReservedUpload(
    picked: readonly PickedTraceFile[],
    destination: { folderId?: string; folder?: string },
  ) {
    setReading(false);
    setError(null);
    setNotice(null);
    setProgress({ phase: "hashing" });
    try {
      const created = await uploadTraceGroup({
        ...destination,
        label: label.trim() || undefined,
        files: picked,
        onProgress: setProgress,
      });
      setFolderChoice(created.folder_id);
      if (creatingFolder) setNewFolderName("");
      setLabel("");
      setNotice(`Uploaded ${created.label}. Status updates live as conversion runs.`);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: traceKeys.folders(userId) }),
        queryClient.invalidateQueries({ queryKey: traceKeys.folder(userId, created.folder_id) }),
      ]);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Trace upload failed.");
    } finally {
      busyRef.current = false;
      setProgress(null);
    }
  }

  /** Handle selection from either the multi-file or directory `<input type="file">`. */
  function handleFileList(list: FileList | null) {
    if (busyRef.current || !list || list.length === 0) return;
    const destination = readDestination();
    if (!destination) return;
    busyRef.current = true;
    const picked: PickedTraceFile[] = Array.from(list, (file) => ({
      path: file.webkitRelativePath || file.name,
      file,
    }));
    void runReservedUpload(picked, destination);
  }

  /** Handle drag-and-drop of trace files or folders onto the drop region. */
  async function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragging(false);
    if (busyRef.current) return;
    const destination = readDestination();
    if (!destination) return;
    busyRef.current = true;
    setReading(true);
    setError(null);
    setNotice(null);
    let picked: PickedTraceFile[];
    try {
      picked = await readDroppedTraceFiles(event.dataTransfer);
    } catch (cause) {
      busyRef.current = false;
      setReading(false);
      setError(cause instanceof Error ? cause.message : "Could not read dropped trace files.");
      return;
    }
    if (picked.length === 0) {
      busyRef.current = false;
      setReading(false);
      setError("Drop one or more trace files or a trace folder.");
      return;
    }
    await runReservedUpload(picked, destination);
  }

  return (
    <div
      role="region"
      aria-label="Upload traces"
      onDragOver={(event) => {
        event.preventDefault();
        if (!busyRef.current) setDragging(true);
      }}
      onDragLeave={(event) => {
        if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) return;
        setDragging(false);
      }}
      onDrop={(event) => void handleDrop(event)}
      className="surface-card space-y-4 p-4 sm:p-5"
    >
      <h3 className="text-base font-semibold">Upload traces</h3>
      <div className="flex flex-wrap items-end gap-4">
        {ownedFolders.length > 0 ? (
          <label htmlFor={folderSelectId} className="grid min-w-0 flex-1 basis-56 gap-1.5 text-[13px] font-medium">
            Target workflow
            <select
              id={folderSelectId}
              className="input h-10 min-w-0 w-full text-sm font-normal"
              disabled={busy}
              value={effectiveChoice}
              onChange={(event) => setFolderChoice(event.target.value)}
            >
              {ownedFolders.map((folder) => (
                <option key={folder.folder_id} value={folder.folder_id}>
                  {folder.name}
                </option>
              ))}
              <option value={NEW_FOLDER_OPTION}>New workflow…</option>
            </select>
          </label>
        ) : null}
        {creatingFolder ? (
          <label htmlFor={newFolderInputId} className="grid min-w-0 flex-1 basis-56 gap-1.5 text-[13px] font-medium">
            New workflow name
            <input
              id={newFolderInputId}
              type="text"
              className="input h-10 min-w-0 w-full text-sm font-normal"
              placeholder="e.g. Refactors"
              disabled={busy}
              value={newFolderName}
              onChange={(event) => setNewFolderName(event.target.value)}
            />
          </label>
        ) : null}
        <label htmlFor={labelInputId} className="grid min-w-0 flex-1 basis-56 gap-1.5 text-[13px] font-medium">
          Trace label (optional)
          <input
            id={labelInputId}
            type="text"
            className="input h-10 min-w-0 w-full text-sm font-normal"
            placeholder="Defaults to lead filename"
            disabled={busy}
            value={label}
            onChange={(event) => setLabel(event.target.value)}
          />
        </label>
      </div>

      <div className={`flex flex-wrap justify-center gap-2 rounded-xl border border-dashed px-3 py-5 transition-colors ${dragging ? "border-accent bg-accent-dim" : "border-field-border"}`}>
        <span className="mb-1 flex w-full items-center justify-center gap-2 text-sm">
          <CloudUpload aria-hidden size={19} className="shrink-0 text-muted" />
          Drop a trace file or folder here
        </span>
        <Button type="button" variant="secondary" disabled={busy} onClick={() => filesInputRef.current?.click()}>
          <Files aria-hidden size={15} /> Choose trace files
        </Button>
        <Button type="button" variant="secondary" disabled={busy} onClick={() => folderInputRef.current?.click()}>
          <FolderOpen aria-hidden size={15} /> Choose trace folder
        </Button>
        <input
          ref={filesInputRef}
          type="file"
          multiple
          aria-label="Trace files input"
          className="sr-only"
          disabled={busy}
          onChange={(event) => {
            handleFileList(event.target.files);
            event.target.value = "";
          }}
        />
        <input
          ref={folderInputRef}
          type="file"
          aria-label="Trace folder input"
          className="sr-only"
          disabled={busy}
          // Folder pickers are not in React's input types yet.
          {...{ webkitdirectory: "", directory: "" }}
          onChange={(event) => {
            handleFileList(event.target.files);
            event.target.value = "";
          }}
        />
      </div>

      <p className="flex items-start gap-2 rounded-xl bg-warn-dim px-3.5 py-3 text-[13px] text-warn">
        <TriangleAlert aria-hidden className="mt-0.5 shrink-0" size={16} />
        Masking catches known secret shapes, not every secret or personal detail.
      </p>

      {progress ? (
        <p role="status" className="text-sm tabular-nums text-accent">
          {progressLabel(progress)}
        </p>
      ) : null}
      {notice ? (
        <p role="status" className="text-sm tabular-nums text-ok">
          {notice}
        </p>
      ) : null}
      {error ? (
        <p role="alert" className="text-sm text-err">
          <CreditRefusalText text={error} />
        </p>
      ) : null}
    </div>
  );
}
