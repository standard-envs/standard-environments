"use client";

import { useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useRouter } from "next/navigation";
import { type FormEvent, type ReactNode, type RefObject, useEffect, useRef, useState } from "react";

import { useRepoSources } from "@/components/repo-imports";
import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import type { EddBoard } from "@/data/edd-client";
import {
  createEvalPlan,
  type CreateEvalPlanInput,
  type EvalPlanSourceInput,
} from "@/data/eval-planner-client";
import { restoreVisibleFocus, trapTab } from "@/lib/modal-focus";

import { attachedRepos } from "./edd-repos-panel";
import { EDD_DIALOG, EDD_LABEL, eddErrorMessage, evalPlannerUrl } from "./edd-types";

interface RepoSourceOption {
  optionKey: string;
  label: string;
  source: EvalPlanSourceInput;
}

interface RepoSourceGroup {
  key: string;
  options: RepoSourceOption[];
}

/** Split board repo attachments into per-folder branch groups, disconnected labels, and unusable entries. */
function plannerSourcesFromBoard(
  board: EddBoard,
  connectedIds: ReadonlySet<string> | null,
): {
  connected: RepoSourceGroup[];
  disconnected: string[];
  unusable: string[];
} {
  const groupsByKey = new Map<string, RepoSourceGroup>();
  const seenOptions = new Set<string>();
  const seenDisconnected = new Set<string>();
  const seenUnusable = new Set<string>();
  const connected: RepoSourceGroup[] = [];
  const disconnected: string[] = [];
  const unusable: string[] = [];
  for (const repo of attachedRepos(board)) {
    const selection = repo.selection;
    if (!selection) {
      if (!seenUnusable.has(repo.id)) {
        seenUnusable.add(repo.id);
        unusable.push(repo.label);
      }
      continue;
    }
    const folder = selection.folder?.trim() || "";
    const selectionKey = `${selection.repo_source_id}:${folder}`;
    if (connectedIds && !connectedIds.has(selection.repo_source_id)) {
      if (!seenDisconnected.has(selectionKey)) {
        seenDisconnected.add(selectionKey);
        disconnected.push(repo.label);
      }
      continue;
    }
    const optionKey = `${selectionKey}:${selection.ref ?? ""}`;
    if (seenOptions.has(optionKey)) continue;
    seenOptions.add(optionKey);
    const option: RepoSourceOption = {
      optionKey,
      label: repo.label,
      source: {
        repo_source_id: selection.repo_source_id,
        ...(selection.ref ? { ref: selection.ref } : {}),
        ...(folder ? { folder } : {}),
      },
    };
    const existing = groupsByKey.get(selectionKey);
    if (existing) {
      existing.options.push(option);
    } else {
      const group: RepoSourceGroup = { key: selectionKey, options: [option] };
      groupsByKey.set(selectionKey, group);
      connected.push(group);
    }
  }
  return { connected, disconnected, unusable };
}

/** Whether a failed create response may still have committed on the service. */
function retryableCreateError(error: unknown): boolean {
  return !(error instanceof DatasetRequestError) || error.status >= 500 || error.status === 429 || error.status === 408;
}

/** Modal creating a new Eval Planner draft seeded from the current EDD board. */
export function EddCreatePlanModal({
  userId, board, hasUnsavedEdits, pendingCreateIds, onClose,
}: {
  userId: string;
  board: EddBoard;
  hasUnsavedEdits: boolean;
  pendingCreateIds: RefObject<Map<string, string>>;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const router = useRouter();
  const sources = useRepoSources(true);
  const mountedRef = useRef(true);
  const dialogRef = useRef<HTMLDivElement>(null);
  const nameInputRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const connectedIds = sources.lookupState === "ready"
    ? new Set(sources.data?.map((source) => source.source_id) ?? [])
    : null;
  const {
    connected: repoSourceGroups,
    disconnected: disconnectedRepos,
    unusable: unusableRepos,
  } = plannerSourcesFromBoard(board, connectedIds);
  const [name, setName] = useState(board.name || board.id);
  const [description, setDescription] = useState(typeof board.goal === "string" ? board.goal : "");
  const [scanRepos, setScanRepos] = useState(true);
  const [branchChoices, setBranchChoices] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const selectedRepoSources = repoSourceGroups.map((group) => {
    const chosenKey = branchChoices[group.key];
    return group.options.find((opt) => opt.optionKey === chosenKey) ?? group.options[0]!;
  });
  const hasSelectableAttachments = repoSourceGroups.length > 0 || disconnectedRepos.length > 0;
  const waitingForConnections = hasSelectableAttachments && sources.lookupState === "waiting";
  const connectionsFailed = hasSelectableAttachments && sources.lookupState === "failed";
  const canScanConnected = sources.lookupState === "ready" && repoSourceGroups.length > 0;
  const noUsableAttachments =
    !waitingForConnections && !connectionsFailed && !canScanConnected && (disconnectedRepos.length > 0 || unusableRepos.length > 0);
  const effectiveScan = scanRepos && canScanConnected;
  const blockedByConnections = scanRepos && (waitingForConnections || connectionsFailed || noUsableAttachments);

  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    nameInputRef.current?.focus();
    return () => restoreVisibleFocus(opener, ["[data-edd-board-picker]"]);
  }, []);

  useEffect(/** Keep focus inside the dialog if a control disables while focused. */ () => {
    const focused = document.activeElement;
    if (focused === document.body || focused?.matches(":disabled")) {
      (busy ? dialogRef.current : nameInputRef.current)?.focus();
    }
  }, [busy, blockedByConnections, sources.lookupState]);

  /** Create the Eval Planner draft and open it in `/tasks?section=eval-planner`. */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedName = name.trim();
    if (busy || !trimmedName || blockedByConnections) return;
    const trimmedDesc = description.trim();
    const useSources = effectiveScan;
    const fingerprint = JSON.stringify([
      board.id,
      trimmedName,
      trimmedDesc,
      useSources,
      useSources ? selectedRepoSources.map((r) => r.source) : null,
    ]);
    const pending = pendingCreateIds.current;
    const requestId = pending.get(fingerprint) ?? crypto.randomUUID();
    pending.set(fingerprint, requestId);
    const body: CreateEvalPlanInput = useSources
      ? {
          request_id: requestId,
          name: trimmedName,
          ...(trimmedDesc ? { description: trimmedDesc, goal: trimmedDesc } : {}),
          sources: selectedRepoSources.map((item) => item.source),
        }
      : {
          request_id: requestId,
          name: trimmedName,
          ...(trimmedDesc ? { description: trimmedDesc } : {}),
        };
    const origin = window.location.search;
    setBusy(true);
    setError(undefined);
    try {
      const created = await createEvalPlan(body);
      pending.delete(fingerprint);
      queryClient.setQueryData(["eval-planner", userId, "draft", created.plan.id], created);
      void queryClient.invalidateQueries({ queryKey: ["eval-planner", userId, "list"] });
      if (mountedRef.current) {
        onClose();
        if (window.location.search === origin) {
          router.push(evalPlannerUrl(origin, created.plan.id));
        }
      }
    } catch (err) {
      if (!retryableCreateError(err)) pending.delete(fingerprint);
      if (mountedRef.current) setError(eddErrorMessage(err, "Could not create Eval Plan."));
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  }

  /** Render the repository scan section for the current GitHub connection state. */
  function renderRepoAttachmentsSection(): ReactNode {
    if (waitingForConnections) {
      return <p role="status" className="text-[12px] text-muted">Checking connected GitHub repositories…</p>;
    }
    if (connectionsFailed) {
      return (
        <div className="grid min-w-0 gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
          <Failure
            text={eddErrorMessage(sources.error, "Could not verify connected GitHub repositories.")}
            onRetry={() => void sources.refetch()}
          />
          <label className="flex items-center gap-2 text-[12px] text-muted">
            <input
              type="checkbox"
              checked={scanRepos}
              disabled={busy}
              onChange={(e) => setScanRepos(e.target.checked)}
            />
            Scan attached GitHub repositories (uncheck to create a blank draft now)
          </label>
        </div>
      );
    }
    if (canScanConnected) {
      return (
        <div className="grid min-w-0 gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
          <label className="flex items-center gap-2 text-[12.5px] font-medium text-text">
            <input
              type="checkbox"
              checked={scanRepos}
              disabled={busy}
              onChange={(e) => setScanRepos(e.target.checked)}
            />
            Scan attached GitHub repositories ({repoSourceGroups.length})
          </label>
          <ul className="grid gap-1.5 text-[11.5px] text-muted">
            {repoSourceGroups.map((group, idx) => {
              const selected = selectedRepoSources[idx]!;
              if (group.options.length === 1) {
                return (
                  <li key={group.key} className="break-all font-mono">
                    {selected.label}
                  </li>
                );
              }
              return (
                <li key={group.key} className="grid gap-1">
                  <label className="grid gap-1 text-[11.5px] text-muted">
                    <span>Multiple branches attached for this folder — choose one to scan:</span>
                    <select
                      aria-label={`Branch for ${group.options[0]!.label}`}
                      className="input w-full min-w-0 font-mono text-[11.5px]"
                      value={selected.optionKey}
                      disabled={busy || !scanRepos}
                      onChange={(e) => setBranchChoices((prev) => ({ ...prev, [group.key]: e.target.value }))}
                    >
                      {group.options.map((opt) => (
                        <option key={opt.optionKey} value={opt.optionKey}>{opt.label}</option>
                      ))}
                    </select>
                  </label>
                </li>
              );
            })}
          </ul>
        </div>
      );
    }
    if (noUsableAttachments) {
      return (
        <div className="grid min-w-0 gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
          <p className="text-[12px] text-muted">
            None of this board’s attached repositories have a usable connected GitHub selection. Remove or rescan them on the board, or uncheck scanning to create a blank Eval Plan draft.
          </p>
          <label className="flex items-center gap-2 text-[12px] text-muted">
            <input
              type="checkbox"
              checked={scanRepos}
              disabled={busy}
              onChange={(e) => setScanRepos(e.target.checked)}
            />
            Scan attached GitHub repositories (uncheck to create a blank draft now)
          </label>
        </div>
      );
    }
    return (
      <p className="text-[12px] text-muted">
        No connected GitHub repositories are attached to this board. This will create a blank Eval Plan draft you can configure in Eval Planner.
      </p>
    );
  }

  return (
    <div
      ref={dialogRef}
      role="dialog"
      aria-modal="true"
      aria-label="Create Eval Plan"
      tabIndex={-1}
      className={EDD_DIALOG}
      onKeyDown={(event) => {
        if (event.key === "Tab" && busy) {
          event.preventDefault();
          dialogRef.current?.focus();
          return;
        }
        trapTab(event, dialogRef.current);
        if (event.key === "Escape" && !busy) onClose();
      }}
    >
      <div className="surface-card grid max-h-[90vh] w-full max-w-lg min-w-0 gap-3 overflow-y-auto rounded-2xl p-5">
        <div className="flex items-start justify-between gap-2">
          <div className="grid min-w-0 gap-0.5">
            <h2 className="text-[15px] font-semibold text-text">Create Eval Plan</h2>
            <p className="break-all font-mono text-[11px] text-faint">From board {board.id}</p>
          </div>
          <button type="button" aria-label="Close create eval plan modal" className="button-secondary" disabled={busy} onClick={onClose}>
            <X className="size-3.5" aria-hidden="true" />
          </button>
        </div>
        {hasUnsavedEdits ? (
          <p role="status" className="text-[12px] text-warn">
            You have unsaved edits on this EDD board; the new Eval Plan starts from the fields below and attached repositories.
          </p>
        ) : null}
        <form className="grid min-w-0 gap-3" onSubmit={(e) => void submit(e)}>
          <label className="grid min-w-0 gap-1">
            <span className={EDD_LABEL}>Plan name</span>
            <input
              ref={nameInputRef}
              className="input w-full min-w-0 text-[13px]"
              value={name}
              disabled={busy}
              required
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label className="grid min-w-0 gap-1">
            <span className={EDD_LABEL}>Goal / description</span>
            <textarea
              rows={2}
              className="input w-full min-w-0 text-[12px]"
              value={description}
              disabled={busy}
              placeholder="What workflow should this Eval Plan evaluate?"
              onChange={(e) => setDescription(e.target.value)}
            />
          </label>
          {renderRepoAttachmentsSection()}
          {disconnectedRepos.length > 0 ? (
            <p role="alert" className="text-[12px] text-warn">
              Excluded disconnected {disconnectedRepos.length === 1 ? "repository" : "repositories"}: {disconnectedRepos.join(", ")}.
            </p>
          ) : null}
          {unusableRepos.length > 0 ? (
            <p role="alert" className="text-[12px] text-warn">
              Excluded {unusableRepos.length === 1 ? "attachment" : "attachments"} without a saved GitHub selection: {unusableRepos.join(", ")}.
            </p>
          ) : null}
          {error ? <Failure text={error} /> : null}
          <div className="flex justify-end gap-2">
            <button type="button" className="button-secondary" disabled={busy} onClick={onClose}>Cancel</button>
            <button type="submit" className="button-primary" disabled={busy || !name.trim() || blockedByConnections}>
              {busy ? "Creating…" : "Create & open plan"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
