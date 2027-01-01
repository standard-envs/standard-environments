"use client";

import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";

import { settingsSectionHref } from "@/app/(app)/settings/settings-sections";
import { useRepoSources } from "@/components/repo-imports";
import { Button } from "@/components/ui/button";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError, errorDetail } from "@/data/dataset-client";
import {
  type EddBoard, fetchEddBoard, generateEddBoard, removeEddRepo, type ScanEddRepoInput, scanEddRepo,
  scanEddRepoInputSchema,
} from "@/data/edd-client";
import { restoreVisibleFocus, trapTab } from "@/lib/modal-focus";

import { asRecord, EDD_DIALOG, EDD_LABEL, eddErrorMessage, eddKeys, eddRepoWriteFilter } from "./edd-types";

/** Recover a scan selection from the proxy's stored source ID and logical path (ADR-0133). */
function scanSelection(repo: Record<string, unknown>): ScanEddRepoInput | undefined {
  const { source_id, path } = repo;
  if (typeof source_id !== "string" || typeof path !== "string" || !path.startsWith(source_id + "/")) return;
  const match = /^(?:default|branch\/([^/]+))(?:\/(.+))?$/.exec(path.slice(source_id.length + 1));
  if (!match) return;
  try {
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
export function attachedRepos(board: EddBoard) {
  if (!Array.isArray(board.repos)) return [];
  return board.repos.map(asRecord).flatMap((repo) => {
    if (!repo || typeof repo.id !== "string") return [];
    const selection = scanSelection(repo);
    const name = typeof repo.name === "string" && repo.name ? repo.name : repo.id;
    const ref = selection ? (selection.ref ?? "Default branch") : undefined;
    const label = [name, ref, selection?.folder].filter(Boolean).join(", ");
    return [{ id: repo.id, name, ref, folder: selection?.folder, label, selection, count: Array.isArray(repo.discovered) ? repo.discovered.length : 0 }];
  });
}

/** A repository write for the board selected at submission. */
type RepoWrite = { boardId: string; send: () => Promise<EddBoard>; refusal: string; validationHint?: string };

/** Track a board's repository writes in the query client across workspace and view changes. */
export function useEddRepoWrites(userId: string, boardId: string | null) {
  const client = useQueryClient();
  const filters = eddRepoWriteFilter(userId, boardId);
  const states = useMutationState({ filters });
  const { mutate } = useMutation({
    mutationKey: filters.mutationKey,
    retry: false,
    /** Publish the saved detail and reconcile it and the list with the service. */
    mutationFn: async ({ boardId: submittedId, send, refusal, validationHint }: RepoWrite) => {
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
        if (status === 422 && validationHint && message === errorDetail(null, status)) {
          throw new Error(validationHint);
        }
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
    submit(send: RepoWrite["send"], refusal: string, validationHint?: string) {
      if (boardId && !isBusy()) mutate({ boardId, send, refusal, validationHint });
    },
  };
}

const GENERATE = "Generate board from repos";
type ReviewedRepo = { name: string; selection: ScanEddRepoInput };
type Confirmation = { id: string; label: string } | { repos: ReviewedRepo[] };

/** Pair the entire shelf with current connections, or explain which attachment needs attention. */
function generationReview(
  repos: ReturnType<typeof attachedRepos>, sources: ReturnType<typeof useRepoSources>,
) {
  const names = new Map(sources.data?.map(/** Index the caller's connections. */ (source) => [source.source_id, source.full_name]));
  const choices: ReviewedRepo[] = [];
  for (const { name, label, selection } of repos) {
    if (!selection) return { problem: `${name} has no saved GitHub selection. Remove it before generating the board.` };
    const connected = names.get(selection.repo_source_id);
    if (!connected) return { problem: `${label} is disconnected. Remove the old attachment. To include this repository again, scan it using its current connection.` };
    choices.push({ name: connected, selection });
  }
  return { choices };
}

/** Keep the consent bound to the connected names and ordered selections the writer saw. */
function sameReview(saved: ReviewedRepo[], current: ReviewedRepo[]) {
  return saved.length === current.length && saved.every(/** Compare each reviewed choice. */ ({ name, selection }, index) => {
    const next = current[index];
    return name === next.name && selection.repo_source_id === next.selection.repo_source_id
      && selection.ref === next.selection.ref && selection.folder === next.selection.folder;
  });
}

/** Confirm a repository change and manage keyboard focus. */
function EddRepoConfirmationDialog({ action, disabled, notice, onClose, onConfirm }: {
  action: Confirmation; disabled: boolean; notice: ReactNode; onClose: () => void; onConfirm: () => void;
}) {
  const generating = "repos" in action;
  const title = generating ? GENERATE : "Remove repository";
  const dialog = useRef<HTMLDivElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    cancel.current?.focus();
    return () => restoreVisibleFocus(opener, ["[data-edd-board-picker]"]);
  }, []);
  useEffect(/** Keep focus inside when a refresh disables Confirm or replaces Retry. */ () => {
    const focused = document.activeElement;
    if (focused === document.body || focused?.matches(":disabled")) cancel.current?.focus();
  }, [disabled, notice]);

  return (
    <div
      ref={dialog} role="dialog" aria-modal="true" aria-label={title} className={EDD_DIALOG}
      onKeyDown={(event) => { trapTab(event, dialog.current); if (event.key === "Escape") onClose(); }}
    >
      <div className="surface-card grid max-h-[90vh] w-full max-w-md min-w-0 gap-3 overflow-y-auto p-5">
        <h3 className="text-[15px] font-semibold text-text">{title}</h3>
        {generating ? (
          <>
            <p className="text-[12.5px] text-muted">Rescan these repositories and update the board’s nodes and paths?</p>
            <ul aria-label="GitHub selections to scan" className="grid gap-2 text-[12.5px]">
              {action.repos.map(/** Show the exact scope of each scan. */ ({ name, selection }, index) => (
                <li key={index} className="break-all">
                  <strong>{name}</strong> · <span className="font-mono">{selection.ref ?? "Default branch"}</span>
                  {" · "}<span className="font-mono">{selection.folder ?? "Repository root"}</span>
                </li>
              ))}
            </ul>
            {notice}
          </>
        ) : <p className="break-words text-[12.5px] text-muted">Remove {action.label} from this board?</p>}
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
  const [folder, setFolder] = useState("");
  const [confirming, setConfirming] = useState<Confirmation>();
  const repos = attachedRepos(board);
  const disabled = writes.busy || Boolean(guard);
  const review = canWrite && sources.lookupState === "ready" ? generationReview(repos, sources) : undefined;
  const generating = confirming && "repos" in confirming;
  const choices = review?.choices;
  const changed = generating && choices && !sameReview(confirming.repos, choices);
  const confirmDisabled = disabled || Boolean(generating && (!choices || changed));
  const sourceAvailable = sources.data?.some((source) => source.source_id === sourceId);

  /** Re-read the connected GitHub repositories after a source lookup fails. */
  function retrySources() {
    void sources.refetch();
  }

  let notice: ReactNode;
  if (sources.lookupState === "waiting") {
    notice = <p role="status" className="text-[12px] text-muted">Loading GitHub repositories…</p>;
  } else if (sources.lookupState === "failed") {
    notice = <Failure text={eddErrorMessage(sources.error, "Could not load GitHub repositories.")} onRetry={retrySources} />;
  } else if (review?.problem || changed) {
    notice = <p role="alert" className="text-[12px] text-warn">{review?.problem ?? "Repositories changed. Cancel and review the new selections."}</p>;
  }

  /** Scan the selected owner connection at the named branch and optional subfolder. */
  function scan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canWrite || disabled || !sourceAvailable) return;
    const ref = branch.trim();
    const subfolder = folder.trim();
    writes.submit(
      () => scanEddRepo(board.id, {
        repo_source_id: sourceId,
        ...(ref && { ref }),
        ...(subfolder && { folder: subfolder }),
      }),
      "Could not scan the repository.",
    );
  }

  /** Submit the reviewed selections or remove the named attachment. */
  function confirm() {
    if (!canWrite || confirmDisabled || !confirming) return;
    if ("repos" in confirming) {
      // The service keeps the saved role and notes for a matching source and path when we omit them.
      const selections = confirming.repos.map(/** Send the reviewed source, branch and folder. */ ({ selection }) => selection);
      writes.submit(
        () => generateEddBoard(board.id, { repos: selections }),
        "Could not generate the board.",
        "Check the selections. Remove duplicates or extra attachments to stay within 100 selections and 20 distinct repository and branch pairs.",
      );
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
                {repo.folder && <span className="break-all font-mono text-muted">{repo.folder}</span>}
                <span className="tabular-nums text-muted">{repo.count} discovered {repo.count === 1 ? "item" : "items"}</span>
              </div>
              {canWrite && (
                <Button type="button" variant="danger-soft" disabled={disabled} aria-label={`Remove repo ${repo.label}`} onClick={() => setConfirming({ id: repo.id, label: repo.label })}>Remove repo</Button>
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
            <label className="grid gap-1">
              <span className={EDD_LABEL}>Subfolder</span>
              <input className="input min-w-0 text-[12px]" value={folder} placeholder="Repository root" disabled={disabled} onChange={(e) => setFolder(e.target.value)} />
            </label>
            <Button type="submit" variant="secondary" disabled={disabled || !sourceAvailable}>Scan GitHub repo</Button>
            <Button type="button" variant="secondary" disabled={disabled || !choices?.length}
              onClick={/** Freeze the displayed selections for review. */ () => { if (choices?.length) setConfirming({ repos: choices }); }}>
              {GENERATE}
            </Button>
          </form>
          {!generating && notice}
          {sources.lookupState === "ready" && sources.data?.length === 0 ? (
            <p className="text-[12px] text-muted">Connect a GitHub repository in <Link className="text-accent underline" href={settingsSectionHref("repositories")}>Settings → Repositories</Link> to scan it.</p>
          ) : null}
          {guard && <p className="text-[12px] text-warn">{guard}</p>}
          {writes.busy && <p role="status" className="text-[12px] text-muted">Updating repositories…</p>}
          {writes.error && <Failure text={writes.error} />}
          {confirming && (
            <EddRepoConfirmationDialog
              action={confirming} disabled={confirmDisabled} notice={notice}
              onClose={() => setConfirming(undefined)} onConfirm={confirm}
            />
          )}
        </>
      )}
    </section>
  );
}
