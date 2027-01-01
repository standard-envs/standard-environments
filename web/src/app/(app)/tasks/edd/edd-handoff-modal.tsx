"use client";

import { useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useRef, useState } from "react";

import { Failure } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import type { EddBoard } from "@/data/edd-client";
import {
  createEvalPlan,
  type CreateEvalPlanInput,
  type EvalPlanSourceInput,
} from "@/data/eval-planner-client";

import { attachedRepos } from "./edd-repos-panel";
import { EDD_DIALOG, EDD_LABEL, eddErrorMessage, evalPlannerUrl } from "./edd-types";

/** Deduplicate connected GitHub repository selections from an EDD board for Eval Planner scans. */
function plannerSourcesFromBoard(board: EddBoard): { label: string; source: EvalPlanSourceInput }[] {
  const seen = new Set<string>();
  const result: { label: string; source: EvalPlanSourceInput }[] = [];
  for (const repo of attachedRepos(board)) {
    const selection = repo.selection;
    if (!selection) continue;
    const folder = selection.folder?.trim() || "";
    const pairKey = `${selection.repo_source_id}:${folder}`;
    if (seen.has(pairKey)) continue;
    seen.add(pairKey);
    result.push({
      label: repo.label,
      source: {
        repo_source_id: selection.repo_source_id,
        ...(selection.ref ? { ref: selection.ref } : {}),
        ...(folder ? { folder } : {}),
      },
    });
  }
  return result;
}

/** Whether a failed create response may still have committed on the service. */
function retryableCreateError(error: unknown): boolean {
  return !(error instanceof DatasetRequestError) || error.status >= 500 || error.status === 429;
}

/** Modal creating a new Eval Planner draft seeded from the current EDD board. */
export function EddCreatePlanModal({
  userId, board, hasUnsavedEdits, onClose,
}: {
  userId: string; board: EddBoard; hasUnsavedEdits: boolean; onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const router = useRouter();
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const repoSources = plannerSourcesFromBoard(board);
  const [name, setName] = useState(board.name || board.id);
  const [description, setDescription] = useState(typeof board.goal === "string" ? board.goal : "");
  const [scanRepos, setScanRepos] = useState(repoSources.length > 0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const pendingRef = useRef<{ fingerprint: string; requestId: string } | null>(null);

  /** Create the Eval Planner draft and open it in `/tasks?section=eval-planner`. */
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedName = name.trim();
    if (busy || !trimmedName) return;
    const trimmedDesc = description.trim();
    const useSources = scanRepos && repoSources.length > 0;
    const fingerprint = JSON.stringify([trimmedName, trimmedDesc, useSources, repoSources.map((r) => r.source)]);
    const requestId = pendingRef.current?.fingerprint === fingerprint
      ? pendingRef.current.requestId
      : crypto.randomUUID();
    pendingRef.current = { fingerprint, requestId };
    const body: CreateEvalPlanInput = useSources
      ? {
          request_id: requestId,
          name: trimmedName,
          ...(trimmedDesc ? { description: trimmedDesc, goal: trimmedDesc } : {}),
          sources: repoSources.map((item) => item.source),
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
      pendingRef.current = null;
      queryClient.setQueryData(["eval-planner", userId, "draft", created.plan.id], created);
      void queryClient.invalidateQueries({ queryKey: ["eval-planner", userId, "list"] });
      if (mountedRef.current) {
        onClose();
        if (window.location.search === origin) {
          router.push(evalPlannerUrl(origin, created.plan.id));
        }
      }
    } catch (err) {
      if (!retryableCreateError(err)) pendingRef.current = null;
      if (mountedRef.current) setError(eddErrorMessage(err, "Could not create Eval Plan."));
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  }

  return (
    <div role="dialog" aria-modal="true" aria-label="Create Eval Plan" className={EDD_DIALOG}>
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
          {repoSources.length > 0 ? (
            <div className="grid min-w-0 gap-2 rounded-[10px] border border-border-soft bg-elev p-3">
              <label className="flex items-center gap-2 text-[12.5px] font-medium text-text">
                <input
                  type="checkbox"
                  checked={scanRepos}
                  disabled={busy}
                  onChange={(e) => setScanRepos(e.target.checked)}
                />
                Scan attached GitHub repositories ({repoSources.length})
              </label>
              <ul className="grid gap-1 text-[11.5px] text-muted">
                {repoSources.map((item) => (
                  <li key={`${item.source.repo_source_id}:${item.source.folder ?? ""}`} className="break-all font-mono">
                    {item.label}
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p className="text-[12px] text-muted">
              No connected GitHub repositories are attached to this board. This will create a blank Eval Plan draft you can configure in Eval Planner.
            </p>
          )}
          {error ? <Failure text={error} /> : null}
          <div className="flex justify-end gap-2">
            <button type="button" className="button-secondary" disabled={busy} onClick={onClose}>Cancel</button>
            <button type="submit" className="button-primary" disabled={busy || !name.trim()}>
              {busy ? "Creating…" : "Create & open plan"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
