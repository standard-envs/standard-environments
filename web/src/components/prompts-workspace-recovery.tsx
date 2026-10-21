"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";

import { discardPromptFile, type PromptInstructionRecovery, type PromptRebaseConflict } from "@/data/prompt-workspaces-client";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { PromptEditor } from "./prompts-workspace-editor";
import { BUTTON, PANEL } from "./prompts-workspace-styles";

/** Recover old instruction drafts without exposing them as current runnable tasks. */
export function PromptRebaseRecovery({ benchmarkId, devUserId, conflict, readOnly, repository, onDirtyChange }: {
  readonly benchmarkId: string;
  readonly devUserId: string;
  readonly conflict: PromptRebaseConflict | null;
  readonly readOnly: boolean;
  readonly repository: string;
  readonly onDirtyChange: (dirty: boolean) => void;
}) {
  const client = useQueryClient();
  const [open, setOpen] = useState<readonly string[]>([]);
  const [dirty, setDirty] = useState<ReadonlySet<string>>(new Set());
  /** Keep list actions from discarding text still held by an editor. */
  const markDirty = useCallback((path: string, unsaved: boolean) => {
    setDirty((current) => {
      if (current.has(path) === unsaved) return current;
      const next = new Set(current);
      if (unsaved) next.add(path);
      else next.delete(path);
      return next;
    });
  }, []);
  const discard = useMutation({
    mutationFn: (file: PromptInstructionRecovery) => discardPromptFile(benchmarkId, file.path, file),
    onSuccess: () => client.invalidateQueries({ queryKey: promptWorkspaceKeys.listing(devUserId, benchmarkId) }),
  });
  useEffect(() => { onDirtyChange(dirty.size > 0); }, [dirty, onDirtyChange]);
  const instructions = conflict?.instructions ?? [];
  const available = new Set(instructions.map((file) => file.path));
  const editors = [...new Set([...open, ...dirty])].filter((path) => available.has(path) || dirty.has(path));
  if (!conflict && dirty.size === 0) return null;
  return <section aria-label="Prompt rebase recovery" className={PANEL}>
    <p className="text-muted">{repository}</p>
    <h2 className="mt-2 font-semibold">Recover retained instruction edits</h2>
    <p role="alert" className="mt-2 text-warn">{conflict?.message ?? "The retained instruction edits were cleared elsewhere. Your unsaved text is kept below."}</p>
    <p className="mt-2">These instructions belong to retained task drafts from the previous import. Open them to inspect or update that old version.
      Discard the retained instruction changes before picking prompts, running tasks or publishing a pull request.</p>
    {readOnly ? <p className="mt-2 text-muted">This benchmark is read-only here; retained instructions can only be inspected.</p> : null}
    <ul aria-label="Retained instruction edits" className="mt-3 space-y-2">
      {instructions.map((file) => <li key={file.path} className="flex flex-wrap items-center gap-2">
        <span className="min-w-0 flex-1 break-all">{file.path}</span>
        {file.digest === null ? <span className="text-warn">deleted in retained draft</span> : null}
        <button type="button" className={BUTTON} aria-label={`Open ${file.path}`}
          onClick={() => setOpen((paths) => paths.includes(file.path) ? paths : [...paths, file.path])}>Open</button>
        {readOnly ? null : <button type="button" className={BUTTON} aria-label={`Discard ${file.path}`}
          disabled={discard.isPending || dirty.has(file.path)} title={dirty.has(file.path) ? "Save or discard unsaved text in its editor first" : undefined}
          onClick={() => discard.mutate(file)}>Discard</button>}
      </li>)}
    </ul>
    {discard.error ? <p role="alert" className="mt-2 text-err">{discard.error.message}</p> : null}
    <div className="mt-3 grid auto-rows-min gap-3 xl:grid-cols-2">
      {editors.map((path) => {
        const version = instructions.find((file) => file.path === path);
        return <PromptEditor key={path} benchmarkId={benchmarkId} devUserId={devUserId}
          path={path} edited readOnly={readOnly} recovery={version} recoveryUnavailable={!available.has(path)} onDirtyChange={markDirty}
          onClose={() => setOpen((paths) => paths.filter((value) => value !== path))} />;
      })}
    </div>
  </section>;
}
