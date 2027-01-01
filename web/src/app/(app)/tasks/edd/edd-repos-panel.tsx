"use client";

import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { useRepoSources } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  type EddBoard, fetchEddBoard, generateEddBoard, removeEddRepo, type ScanEddRepoInput, scanEddRepo,
  scanEddRepoInputSchema,
} from "@/data/edd-client";
import { restoreVisibleFocus, trapTab } from "@/lib/modal-focus";

import { asRecord, EDD_DIALOG, EDD_LABEL, eddErrorMessage, eddKeys } from "./edd-types";

/** Recover a scan selection from the proxy's stored source ID and logical path (ADR-0133). */
function scanSelection(repo: Record<string, unknown>): ScanEddRepoInput | undefined {
  const { source_id, path } = repo;
  if (typeof source_id !== "string" || typeof path !== "string" || !path.startsWith(source_id + "/")) return;
  const match = /^(?:default|branch\/([^/]+))(?:\/(.+))?$/.exec(path.slice(source_id.length + 1));
  if (!match) return;
  try {
    // The hosted generator keeps the stored role and notes when it matches the attachment.
    const parsed = scanEddRepoInputSchema.safeParse({
      repo_source_id: source_id,
      ...(match[1] && { ref: decodeURIComponent(match[1]) }),
      ...(match[2] && { folder: decodeURIComponent(match[2]) }),
    });
    return parsed.success ? parsed.data : undefined;
  } catch (error) {
    if (!(error instanceof URIError)) throw error;
  }
}

/** Read the repository shelf from a passthrough board. */
function attachedRepos(board: EddBoard) {
  if (!Array.isArray(board.repos)) return [];
  return board.repos.map(asRecord).flatMap((repo) => {
    if (!repo || typeof repo.id !== "string") return [];
    const selection = scanSelection(repo);
    const name = typeof repo.name === "string" && repo.name ? repo.name : repo.id;
    const ref = selection ? (selection.ref ?? "Default branch") : undefined;
    const label = [name, ref, selection?.folder].filter(Boolean).join(", ");
    return [{ id: repo.id, name, ref, label, count: Array.isArray(repo.discovered) ? repo.discovered.length : 0, selection }];
  });
}

/** A repository write for the board selected at submission. */
type RepoWrite = { boardId: string; send: () => Promise<EddBoard>; refusal: string };

/** Track a board's repository writes in the query client across workspace and view changes. */
export function useEddRepoWrites(userId: string, boardId: string | null) {
  const client = useQueryClient();
  const mutationKey = ["edd-repos", userId, boardId];
  const filters = { mutationKey, exact: true };
  const states = useMutationState({ filters });
  const { mutate } = useMutation({
    mutationKey,
    retry: false,
    /** Publish the saved detail and reconcile it and the list with the service. */
    mutationFn: async ({ boardId: submittedId, send, refusal }: RepoWrite) => {
      const detail = { queryKey: eddKeys.board(userId, submittedId) };
      const list = { queryKey: eddKeys.boards(userId) };
      try {
        const saved = await send();
        await client.cancelQueries(detail);
        client.setQueryData(detail.queryKey, saved);
        void client.invalidateQueries(detail);
        void client.invalidateQueries(list);
      } catch (error) {
        const status = error instanceof DatasetRequestError ? error.status : undefined;
        if (status === 404 || status === 409) {
          await client.cancelQueries(detail);
          // The workspace renders recovery errors from the detail query.
          await Promise.allSettled([
            client.fetchQuery({
              ...detail, staleTime: 0, retry: false,
              // This recovery read belongs to the write and survives changing boards.
              queryFn: () => fetchEddBoard(submittedId),
            }),
            client.invalidateQueries(list),
          ]);
        }
        const message = eddErrorMessage(error, refusal);
        throw new Error(status === 409 ? message + " Review the board and repository selection before trying again." : message);
      }
    },
  });
  const error = states.at(-1)?.error;

  /** Read the board's write lock at submission time. */
  function isBusy() {
    return client.isMutating(filters) > 0;
  }

  return {
    busy: states.some((state) => state.status === "pending"),
    error: error instanceof Error ? error.message : undefined,
    isBusy,
    /** Start at most one repository write for this board at a time. */
    submit(send: RepoWrite["send"], refusal: string) {
      if (boardId && !isBusy()) mutate({ boardId, send, refusal });
    },
  };
}

/** A repository to scan, named by the owner's connection. */
type GenerationRepo = { id: string; name: string; selection: ScanEddRepoInput };

/** The action and values shown to the user before a write. */
type RepoConfirmation =
  | { action: "generate"; repos: GenerationRepo[] }
  | { action: "remove"; id: string; label: string };

type GenerationReview = "waiting" | "failed" | "current" | "changed";

/** Show the pending repository action and manage its keyboard focus. */
function EddRepoConfirmationDialog({
  action, review, sourceError, disabled, onRetry, onClose, onConfirm,
}: {
  action: RepoConfirmation; review: GenerationReview; sourceError?: string; disabled: boolean;
  onRetry: () => void; onClose: () => void; onConfirm: () => void;
}) {
  const dialog = useRef<HTMLDivElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const generating = action.action === "generate";
  const title = generating ? "Generate board from repos" : "Remove repository";
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    cancel.current?.focus();
    return () => restoreVisibleFocus(opener, ["[data-edd-board-picker]"]);
  }, []);

  return (
    <div
      ref={dialog} role="dialog" aria-modal="true" aria-label={title} className={EDD_DIALOG}
      onKeyDown={(event) => { trapTab(event, dialog.current); if (event.key === "Escape") onClose(); }}
    >
      <div className="surface-card grid max-h-[90vh] w-full max-w-md min-w-0 gap-3 overflow-y-auto p-5">
        <h3 className="text-[15px] font-semibold text-text">{title}</h3>
        <p className="break-words text-[12.5px] text-muted">
          {generating ? "Scan these GitHub selections again and update the board's nodes and paths?" : `Remove ${action.label} from this board?`}
        </p>
        {generating && (
          <ul aria-label="GitHub selections to scan" className="divide-y divide-border-soft text-[12.5px]">
            {action.repos.map(({ id, name, selection }) => (
              <li key={id} className="grid min-w-0 gap-1 break-all py-2">
                <strong className="text-text">{name}</strong>
                <span className="font-mono text-muted">{selection.ref ?? "Default branch"}</span>
                <span className="font-mono text-muted">{selection.folder ?? "Repository root"}</span>
              </li>
            ))}
          </ul>
        )}
        {generating && review === "waiting" && <p role="status" className="text-[12px] text-muted">Checking GitHub connections…</p>}
        {generating && review === "failed" && sourceError && <Failure text={sourceError} onRetry={onRetry} />}
        {generating && review === "changed" && <p role="status" className="text-[12px] text-warn">The GitHub selections changed. Cancel and review them again.</p>}
        <div className="flex justify-end gap-2">
          <Button ref={cancel} type="button" variant="ghost" onClick={onClose}>Cancel</Button>
          <Button type="button" variant={generating ? "primary" : "danger"} disabled={disabled} onClick={onConfirm}>
            {generating ? "Confirm generation" : "Confirm removal"}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** Attached repo metadata and the selected board's GitHub controls. */
export function EddReposPanel({ board, canWrite, guard, writes }: {
  board: EddBoard; canWrite: boolean; guard?: string; writes: ReturnType<typeof useEddRepoWrites>;
}) {
  const sources = useRepoSources(canWrite);
  const [sourceId, setSourceId] = useState("");
  const [branch, setBranch] = useState("");
  const [confirming, setConfirming] = useState<RepoConfirmation>();
  const repos = attachedRepos(board);
  const connected = new Map(sources.data?.map((source) => [source.source_id, source.full_name]));
  const generationRepos = repos.flatMap(({ id, selection }) => {
    if (!selection) return [];
    const name = connected.get(selection.repo_source_id);
    return name ? [{ id, name, selection }] : [];
  });
  const incompleteShelf = Array.isArray(board.repos)
    && (repos.length !== board.repos.length || repos.some(({ selection }) => !selection));
  const missingConnection = !incompleteShelf && generationRepos.length !== repos.length;
  const disabled = writes.busy || Boolean(guard);
  const sourceAvailable = connected.has(sourceId);
  // Open with a complete selection so a later lookup can be compared with what the writer reviewed.
  const generateDisabled = disabled || !repos.length || incompleteShelf || missingConnection;
  const generating = confirming?.action === "generate";
  const sourceError = sources.isError ? eddErrorMessage(sources.error, "Could not load GitHub repositories.") : undefined;
  let review: GenerationReview = "current";
  if (sourceError) {
    review = "failed";
  } else if (!sources.data) {
    review = "waiting";
  } else if (generating && JSON.stringify(confirming.repos) !== JSON.stringify(generationRepos)) {
    review = "changed";
  }

  /** Re-read the connected GitHub repositories after a source lookup fails. */
  function retrySources() {
    void sources.refetch();
  }

  /** Scan the selected owner connection at the named branch or GitHub's default. */
  function scan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canWrite || disabled || !sourceAvailable) return;
    const ref = branch.trim();
    writes.submit(
      () => scanEddRepo(board.id, { repo_source_id: sourceId, ...(ref && { ref }) }),
      "Could not scan the repository.",
    );
  }

  /** Apply the confirmed whole-shelf generation or single-row removal. */
  function confirm() {
    if (!canWrite || disabled || !confirming) return;
    if (confirming.action === "generate") {
      if (generateDisabled || review !== "current") return;
      const repos = confirming.repos.map(({ selection }) => selection);
      writes.submit(() => generateEddBoard(board.id, { repos }), "Could not generate the board.");
    } else {
      writes.submit(() => removeEddRepo(board.id, confirming.id), "Could not remove the repository.");
    }
    setConfirming(undefined);
  }

  return (
    <section aria-label="Repositories" className="surface-card grid min-w-0 gap-3 p-4">
      <h2 className="text-[14px] font-semibold text-text">Repositories</h2>
      {repos.length ? (
        <ul className="divide-y divide-border-soft">
          {repos.map((repo) => (
            <li key={repo.id} className="flex min-w-0 flex-wrap items-center justify-between gap-2 py-2 text-[12.5px]">
              <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
                <strong className="break-all font-semibold text-text">{repo.name}</strong>
                {repo.ref && <span className="break-all font-mono text-muted">{repo.ref}</span>}
                {repo.selection?.folder && <span className="break-all font-mono text-muted">{repo.selection.folder}</span>}
                <span className="tabular-nums text-muted">{repo.count} discovered {repo.count === 1 ? "item" : "items"}</span>
              </div>
              {canWrite && (
                <Button type="button" variant="danger-soft" disabled={disabled} aria-label={`Remove repo ${repo.label}`} onClick={() => setConfirming({ action: "remove", id: repo.id, label: repo.label })}>Remove repo</Button>
              )}
            </li>
          ))}
        </ul>
      ) : <p className="text-[12.5px] text-muted">No repositories attached.</p>}
      {canWrite && (
        <>
          <form className="flex min-w-0 flex-wrap items-end gap-2" onSubmit={scan}>
            <label className="grid min-w-0 max-w-full gap-1">
              <span className={EDD_LABEL}>GitHub repository</span>
              <select className="input max-w-full text-[12px]" value={sourceId} disabled={disabled || !sources.data?.length} onChange={(e) => setSourceId(e.target.value)}>
                <option value="">Choose a repository</option>
                {sources.data?.map((source) => <option key={source.source_id} value={source.source_id}>{source.full_name}</option>)}
              </select>
            </label>
            <label className="grid gap-1">
              <span className={EDD_LABEL}>Branch</span>
              <input className="input min-w-0 text-[12px]" value={branch} placeholder="Default branch" disabled={disabled} onChange={(e) => setBranch(e.target.value)} />
            </label>
            <Button type="submit" variant="secondary" disabled={disabled || !sourceAvailable}>Scan GitHub repo</Button>
            <Button type="button" variant="secondary" disabled={generateDisabled} onClick={() => setConfirming({ action: "generate", repos: generationRepos })}>Generate board from repos</Button>
          </form>
          {sources.isPending && !generating ? <p role="status" className="text-[12px] text-muted">Loading GitHub repositories…</p> : null}
          {sourceError && !(generating && review === "failed") ? <Failure text={sourceError} onRetry={retrySources} /> : null}
          {sources.data?.length === 0 ? (
            <p className="text-[12px] text-muted">Connect a GitHub repository in <Link className="text-accent underline" href={settingsSectionHref("repositories")}>Settings → Repositories</Link> to scan it.</p>
          ) : null}
          {incompleteShelf && <p className="text-[12px] text-warn">Generation requires a GitHub scan selection for each attached repository.</p>}
          {missingConnection && sources.data && <p className="text-[12px] text-warn">Reconnect or remove attachments without a GitHub connection before generating.</p>}
          {guard && <p className="text-[12px] text-warn">{guard}</p>}
          {writes.busy && <p role="status" className="text-[12px] text-muted">Updating repositories…</p>}
          {writes.error && <Failure text={writes.error} />}
          {confirming && (
            <EddRepoConfirmationDialog
              action={confirming} review={review} sourceError={sourceError}
              disabled={generating ? generateDisabled || review !== "current" : disabled}
              onRetry={retrySources} onClose={() => setConfirming(undefined)} onConfirm={confirm}
            />
          )}
        </>
      )}
    </section>
  );
}
