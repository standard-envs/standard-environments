"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useContext, useEffect, useRef, useState } from "react";
import { CustomBenchmarkEditReset } from "@/lib/custom-benchmark-edit-reset";
import { afterCurrentQueryReads } from "@/lib/live-events";

import { discardPromptFile, PromptFileNotText, savePromptFile, type PromptRecoveryVersion } from "@/data/prompt-workspaces-client";
import { promptWorkspaceKeys, usePromptFile } from "@/data/prompt-workspaces-hooks";
import { BUTTON } from "./prompts-workspace-styles";

/** A card's one primary action while it can act: the accent fill. */
const PRIMARY_BUTTON =
  "rounded border border-accent bg-accent px-2 py-1 text-[12px] font-semibold text-accent-fg hover:opacity-90";

/** One file's editor: save, discard or close, warning when it changed underneath. */
export function PromptEditor({
  benchmarkId,
  devUserId,
  path,
  edited,
  readOnly,
  recoveryUnavailable = false,
  recovery,
  onClose,
  onDirtyChange,
}: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly path: string;
  readonly edited: boolean;
  readonly readOnly: boolean;
  readonly recoveryUnavailable?: boolean;
  readonly recovery?: PromptRecoveryVersion;
  readonly onClose: () => void;
  /** Told whether this editor holds unsaved text, so the page can hold a GitHub push. */
  readonly onDirtyChange: (path: string, dirty: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const [boundRecovery, setBoundRecovery] = useState(recovery);
  const editReset = useContext(CustomBenchmarkEditReset);
  const [seenEditReset, setSeenEditReset] = useState(editReset);
  // The text the draft started from, to tell when the file changed under it.
  const [draftBase, setDraftBase] = useState<string | null>(null);
  if (seenEditReset !== editReset) {
    setSeenEditReset(editReset);
    setDraft(null);
    setDraftBase(null);
    setBoundRecovery(recovery);
  }
  const versionChanged = Boolean(recovery && (recovery.draftId !== boundRecovery?.draftId || recovery.revisionId !== boundRecovery?.revisionId));
  if (draft === null && versionChanged) setBoundRecovery(recovery);
  // Review note: every ticked file loads its text at once by the principal's choice: no
  // editor starts minimized and no read is capped. A selection is what the user ticked,
  // each file holds at most 2 MiB, and capacity is scaled on the server, not refused here.
  const file = usePromptFile(devUserId, benchmarkId, path, boundRecovery);
  const lastFileReset = useRef(editReset);
  useEffect(/** A lost Edit grant refreshes this open file after discarding its draft. */ () => {
    if (lastFileReset.current === editReset) return;
    lastFileReset.current = editReset;
    const exactFile = { queryKey: promptWorkspaceKeys.file(devUserId, benchmarkId, path, boundRecovery), exact: true };
    void afterCurrentQueryReads(queryClient, exactFile, /** Reread the saved text after any older read. */ () =>
      queryClient.invalidateQueries(exactFile, { cancelRefetch: false }));
  }, [benchmarkId, boundRecovery, devUserId, editReset, path, queryClient]);
  /** Refetches the listing and this file after a save or discard. */
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
      queryClient.invalidateQueries({ queryKey: promptWorkspaceKeys.file(devUserId, benchmarkId, path) }),
    ]);
  const save = useMutation({
    mutationFn: (text: string) => savePromptFile(benchmarkId, path, text, boundRecovery),
    onSuccess: async (savedVersion) => {
      if (boundRecovery && savedVersion) setBoundRecovery(savedVersion);
      await refresh();
      setDraft(null);
    },
  });
  const discard = useMutation({
    mutationFn: () => discardPromptFile(benchmarkId, path, boundRecovery),
    onSuccess: async () => {
      await refresh();
      setDraft(null);
    },
  });
  const dirty = draft !== null;
  useEffect(() => {
    onDirtyChange(path, dirty);
    return () => onDirtyChange(path, false);
  }, [dirty, onDirtyChange, path]);
  const recoveryLost = recoveryUnavailable || (versionChanged && !save.isPending);
  const notText = file.error instanceof PromptFileNotText && !recoveryLost;
  const text = draft ?? file.data ?? "";
  const busy = save.isPending || discard.isPending;
  // A save or discard rereads the file before it clears the draft, so its own write is no conflict.
  const changedUnderDraft = draft !== null && !busy && file.data !== undefined && file.data !== draftBase;
  const error = file.error ?? save.error ?? discard.error;
  const parts = path.split("/");
  const fileName = parts.at(-1);
  // The folder holding the file names its skill or task, which tells two SKILL.md apart.
  const folderName = parts.at(-2) ?? "";
  return (
    <section aria-label={path} data-theme="light" className="paper flex flex-col overflow-hidden rounded-xl border text-[13px]">
      <header className="flex items-center gap-2 border-b border-border-soft px-4 py-2.5">
        <span className="flex min-w-0 flex-1 items-baseline gap-2" title={path}>
          <span className="shrink-0 font-semibold">{fileName}</span>
          <span className="min-w-0 truncate text-[12px] text-faint">{folderName}</span>
        </span>
        {draft !== null ? <span className="text-warn">unsaved</span> : edited ? <span className="text-accent">edited</span> : null}
        {readOnly || notText ? null : (
          <>
            <button
              type="button"
              className={draft !== null && !busy && !recoveryLost ? PRIMARY_BUTTON : BUTTON}
              aria-label={`Save ${path}`}
              disabled={draft === null || busy || recoveryLost}
              onClick={() => save.mutate(text)}
            >
              Save
            </button>
            <button
              type="button"
              className={BUTTON}
              aria-label={`Discard ${path}`}
              disabled={(!edited && draft === null) || busy}
              onClick={() => (edited && !recoveryLost ? discard.mutate() : setDraft(null))}
            >
              {recoveryLost ? "Discard unsaved text" : "Discard"}
            </button>
          </>
        )}
        <button
          type="button"
          className={BUTTON}
          aria-label={`Close ${path}`}
          disabled={dirty}
          title={dirty ? "Save or discard first" : undefined}
          onClick={onClose}
        >
          Close
        </button>
      </header>
      {error ? (
        <p role="alert" className="px-4 py-2 text-err">
          {error.message}
        </p>
      ) : null}
      {recoveryLost ? <p role="status" className="px-4 py-2 text-warn">{boundRecovery
        ? "This retained draft changed or was cleared elsewhere. Copy or discard the unsaved text; it cannot be saved to the current task."
        : "This file is no longer declared in the workspace. Copy or discard the unsaved text; it cannot be saved here."}</p> : null}
      {changedUnderDraft && !recoveryLost ? (
        <p role="status" className="px-4 py-2 text-warn">
          This file changed since you started editing; Discard to see it, or Save to
          overwrite it.
        </p>
      ) : null}
      {notText ? null : (
        <textarea
          aria-label={`Edit ${path}`}
          className="min-h-64 resize-y bg-panel px-4 py-3 font-mono text-[12.5px] leading-[1.6] text-text focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
          value={text}
          readOnly={readOnly || recoveryLost}
          disabled={file.isPending || busy}
          onChange={(event) => {
            if (draft === null) setDraftBase(file.data ?? "");
            setDraft(event.target.value);
          }}
        />
      )}
    </section>
  );
}
