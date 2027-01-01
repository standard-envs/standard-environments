"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Check, Copy, X } from "lucide-react";
import Link from "next/link";
import { type FormEvent, useRef, useState } from "react";

import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import type { EddBoard } from "@/data/edd-client";
import { evalArtifactPullCommand, refinementKeys, saveEddArtifact, type SaveEddArtifactRequest } from "@/data/refinement-client";

import { artifactWriteFailure } from "../eval-artifact-write";
import { boardArtifact, copyToClipboard, EDD_DIALOG, eddKeys, parsePortBase } from "./edd-types";

/** One board's save options and what its last save is doing or answered. */
interface EddLibrarySave {
  scaffold: boolean; port: string; busy?: boolean;
  /** The board's `updated_at` when the answer below was asked for. */
  version?: unknown;
  error?: string; saved?: boolean; retry?: SaveEddArtifactRequest;
}

const NEW_SAVE: EddLibrarySave = { scaffold: true, port: "" };
const NO_ANSWER = { error: undefined, saved: undefined, retry: undefined };

/** Library saves for each board, outliving the dialog and a switch to another board. */
export function useEddLibrary(userId: string) {
  const queryClient = useQueryClient();
  const sending = useRef(new Set<string>());
  const [saves, setSaves] = useState<ReadonlyMap<string, EddLibrarySave>>(new Map());

  /** Change one board's save from its latest value. */
  function change(boardId: string, patch: Partial<EddLibrarySave>) {
    setSaves((all) => new Map(all).set(boardId, { ...(all.get(boardId) ?? NEW_SAVE), ...patch }));
  }

  /** The board's save, without an answer that was about an earlier version of the board. */
  function saveOf(board: EddBoard): EddLibrarySave {
    const save = saves.get(board.id) ?? NEW_SAVE;
    // The service answers a repeated request before it reads the board, so an edited board needs a new one.
    return save.version === board.updated_at ? save : { ...save, ...NO_ANSWER };
  }

  return {
    saveOf,

    /** Change the options, which makes the next press a new save. */
    edit: (boardId: string, patch: Partial<Pick<EddLibrarySave, "scaffold" | "port">>) => change(boardId, { ...patch, ...NO_ANSWER }),

    /** Save the stored board, repeating the kept request when the last outcome is unknown. */
    async submit(board: EddBoard) {
      if (sending.current.has(board.id)) return;
      const { scaffold, port, retry } = saveOf(board);
      const parsed = parsePortBase(scaffold ? port : "");
      const version = board.updated_at;
      if (parsed.error) return change(board.id, { ...NO_ANSWER, version, error: parsed.error });
      const body = retry ?? {
        request_id: crypto.randomUUID(), include_scaffold: scaffold,
        ...(parsed.value !== undefined && { port_base: parsed.value }),
      };
      const boardKey = eddKeys.board(userId, board.id);
      sending.current.add(board.id);
      change(board.id, { ...NO_ANSWER, version, busy: true });
      try {
        const receipt = await saveEddArtifact(board.id, body);
        queryClient.setQueryData(boardKey, (current?: EddBoard) => current && { ...current, eval_artifact: receipt });
        void queryClient.invalidateQueries({ queryKey: boardKey });
        void queryClient.invalidateQueries({ queryKey: refinementKeys.evalArtifactsAll(userId) });
        change(board.id, { busy: false, saved: true });
      } catch (error) {
        if (error instanceof DatasetRequestError && error.status === 404) void queryClient.invalidateQueries({ queryKey: boardKey });
        const failure = artifactWriteFailure(error as Error);
        change(board.id, { busy: false, error: failure.message, retry: failure.recovery === "retry" ? body : undefined });
      } finally {
        sending.current.delete(board.id);
      }
    },
  };
}

/** Link to the board's saved copy in the Eval library, or nothing when it has none. */
export function EddSavedLink({ board }: { board: EddBoard }) {
  const artifact = boardArtifact(board);
  if (!artifact) return null;
  const params = new URLSearchParams({ section: "eval-library", view: "artifacts", artifactSection: "edd", artifact: artifact.id });
  return <Link className="text-[12.5px] text-accent underline" href={`/tasks?${params}`}>Open saved artifact</Link>;
}

/** Save to library dialog: the scaffold options, the last answer, and the saved copy's link and pull command. */
export function EddSaveModal({ board, library, repoBusy, onSave, onClose }: {
  board: EddBoard; library: ReturnType<typeof useEddLibrary>; repoBusy: boolean; onSave: () => void; onClose: () => void;
}) {
  const [copied, setCopied] = useState<string>();
  const save = library.saveOf(board);
  const artifact = boardArtifact(board);
  const command = artifact && evalArtifactPullCommand("edd", artifact.id, artifact.revision);
  const idleLabel = save.retry ? "Retry save" : "Save to library";

  /** Save without leaving the page. */
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    onSave();
  }

  return (
    <div role="dialog" aria-modal="true" aria-label="Save to library" className={EDD_DIALOG}>
      <div className="surface-card grid max-h-[90vh] w-full max-w-lg min-w-0 gap-3 overflow-y-auto rounded-2xl p-5">
        <div className="flex items-start justify-between gap-2">
          <div className="grid min-w-0 gap-0.5">
            <h2 className="text-[15px] font-semibold text-text">Save to library</h2>
            <p className="break-all font-mono text-[11px] text-faint">{board.id}</p>
          </div>
          <button type="button" aria-label="Close save to library" className="button-secondary" onClick={onClose}><X className="size-3.5" aria-hidden="true" /></button>
        </div>
        <form className="grid min-w-0 gap-3" onSubmit={submit}>
          <label className="flex items-center gap-2 text-[12.5px] text-text">
            <input type="checkbox" checked={save.scaffold} disabled={save.busy} onChange={(e) => library.edit(board.id, { scaffold: e.target.checked })} />
            Include Compose scaffold
          </label>
          <label className="flex items-center gap-2 text-[12.5px] text-text">
            Port base
            <input className="input w-24 font-mono text-[12px]" value={save.port} placeholder="default" disabled={save.busy || !save.scaffold} onChange={(e) => library.edit(board.id, { port: e.target.value })} />
          </label>
          {save.error ? <Failure text={save.error} /> : null}
          {save.saved && artifact ? <p role="status" className="text-[12px] text-ok">Saved to library.</p> : null}
          {repoBusy ? <p role="status" className="text-[12px] text-muted">Wait for the repository update to finish.</p> : null}
          <button type="submit" className="button-primary justify-self-end" disabled={save.busy || repoBusy}>{save.busy ? "Saving…" : idleLabel}</button>
        </form>
        {command ? (
          <section aria-label="Saved artifact" className="grid min-w-0 gap-2 border-t border-border-soft pt-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <EddSavedLink board={board} />
              <button type="button" className="button-secondary gap-1.5" onClick={async () => { if (await copyToClipboard(command)) setCopied(command); }}>
                {copied === command ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
                {copied === command ? "Copied" : "Copy command"}
              </button>
            </div>
            <pre className="overflow-x-auto rounded-lg bg-bg px-3 py-2 font-mono text-[12px] text-text"><code>{command}</code></pre>
          </section>
        ) : null}
      </div>
    </div>
  );
}
