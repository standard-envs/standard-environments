"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { qaRequest } from "@/data/task-qa-client";

/** Apply a reviewed refinement to Prompts as a draft or reject it with feedback. */
export function PromptsDraftReview({
  refinementId,
  base,
  benchmarkId,
  candidateOverlayId,
  feedback,
  diffPaths,
  ready,
  busy,
  revising,
  onBusyChange,
  onClearError,
  onRefresh,
  onRevise,
  renderEvidence,
}: {
  refinementId: string;
  base: string;
  benchmarkId?: string;
  candidateOverlayId?: string | null;
  feedback: { decision?: string; refinement_id?: string }[];
  diffPaths: string[];
  ready: boolean;
  busy: boolean;
  revising: boolean;
  onBusyChange: (busy: boolean) => void;
  onClearError: () => void;
  onRefresh: () => Promise<void>;
  onRevise: () => void;
  renderEvidence: (onDiffOpened: (path: string) => void) => ReactNode;
}) {
  const [reason, setReason] = useState("");
  const [reviewedPaths, setReviewedPaths] = useState<string[]>([]);
  const [draftSaved, setDraftSaved] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const queryClient = useQueryClient();
  const applied = draftSaved || feedback.some((item) =>
    item.decision === "apply_draft" && item.refinement_id === refinementId,
  );
  const diffReviewed = diffPaths.length > 0 && diffPaths.every((path) => reviewedPaths.includes(path));

  /** Apply a Prompts draft or reject it with the entered feedback. */
  async function decide(decision: "apply_draft" | "reject") {
    onBusyChange(true);
    setSaving(decision === "apply_draft");
    onClearError();
    setError("");
    try {
      await qaRequest(`${base}/refinements/${refinementId}/decision`, "POST",
        decision === "apply_draft"
          ? {
              decision,
              reason,
              reviewed_candidate_overlay_id: candidateOverlayId,
            }
          : { decision, reason },
      );
      if (decision === "apply_draft") {
        setDraftSaved(true);
        await queryClient.invalidateQueries({ predicate: ({ queryKey }) =>
          queryKey[0] === "custom-benchmarks" && queryKey[2] === benchmarkId && queryKey[3] === "prompts",
        });
        await queryClient.invalidateQueries({ queryKey: ["refinement-targets"] });
      }
      await onRefresh();
    } catch (cause) {
      setError(String(cause));
      await onRefresh();
    } finally {
      setSaving(false);
      onBusyChange(false);
    }
  }

  return (
    <>
      {renderEvidence((path) => setReviewedPaths((paths) =>
        paths.includes(path) ? paths : [...paths, path],
      ))}
      {error ? <p role="alert" className="text-err">{error}</p> : null}
      {ready ? (
        <div className="space-y-2">
          <p>Open each diff above, then save the reviewed changes as drafts in Prompts.</p>
          <label className="block">
            Review feedback
            <textarea className="block w-full border border-border-soft bg-panel p-2"
              value={reason} onChange={(event) => setReason(event.target.value)}
              placeholder="Explain your decision, including quality and regressions." />
          </label>
          <button className="button-primary"
            disabled={busy || !diffReviewed || !reason.trim() || !candidateOverlayId}
            onClick={() => void decide("apply_draft")}>
            {saving ? "Saving drafts…" : "Apply to Prompts"}
          </button>
          <button className="button-secondary"
            disabled={busy || !reason.trim()}
            onClick={() => void decide("reject")}>
            Reject with feedback
          </button>
        </div>
      ) : null}
      {applied ? (
        <p role="status">Saved as drafts. <a className="underline" href={`/benchmarks/custom/${benchmarkId}?view=prompts`}>Open Prompts to test changes</a></p>
      ) : null}
      {ready ? (
        <button className="button-secondary" disabled={busy} onClick={onRevise}>
          {revising ? "Loading skills…" : applied ? "Refine these drafts with feedback" : "Revise proposal"}
        </button>
      ) : null}
    </>
  );
}
