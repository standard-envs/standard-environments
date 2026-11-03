"use client";

import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import type { RowMenuItem } from "@/components/ui/row-menu";
import { fetchRunHumanReview, humanReviewKeys, openHumanReview, type HumanReview } from "@/data/human-reviews-client";
import { ACTIVE_RUN_STATUSES, type Run } from "@/data/runs-client";
import { useIdentity } from "@/lib/identity";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import { useHumanReviewEvents } from "@/lib/use-human-review-events";

import { HumanReviewReader } from "./human-review-reader";

// The read's states short of ready: a round's own, plus awaiting_preparation before one exists.
const STATE_LABELS: Record<string, string> = {
  collecting_runs: "Collecting runs", waiting_for_artifacts: "Waiting for retained artifacts",
  awaiting_preparation: "Preparing documents", insufficient_eligible_outputs: "Insufficient eligible outputs",
};

/** Say why a review did not open (no review, not ready, read-only), or that it is now ready. */
function reviewNotice(review: HumanReview): string {
  // Unsupported is this launch's own state (no round exists yet), not proof the task has none.
  if (review.state === "unsupported") {
    return "No review covers this run: its launch captured no review settings or ran repeat attempts.";
  }
  if (review.state === "ready") {
    return review.canReview ? "Ready to review: choose Review task outputs to open it."
      : "View access is read-only. Inspect retained documents in the trial Outputs view; Edit access is required to open a personal review.";
  }
  const label = STATE_LABELS[review.state] ?? review.state.replaceAll("_", " ");
  const counts = `${review.eligibleCount}/${review.intendedCount} eligible`;
  return review.state === "insufficient_eligible_outputs"
    ? `${label} (${counts}): at least two eligible outputs are required to vote.`
    : `${label} · ${counts}.`;
}

/** What opening a run's review needs: the run, its task, and whether it finished. */
export type ReviewedRun = Pick<Run, "jobId" | "taskId" | "taskName" | "status">;

/** Offer "Review task outputs" on a finished run: any run of a task opens that task's
 * one round, across its models, versions and run groups. */
export function useRunHumanReview(run: ReviewedRun): { item: RowMenuItem | null; view: ReactNode } {
  const { identity } = useIdentity();
  const client = useQueryClient();
  const [opened, setOpened] = useState<HumanReview | null>(null);
  // The group whose read a shown notice reflects; its review events refetch that read.
  const [waiting, setWaiting] = useState<string | null>(null);
  const live = useQuery({
    queryKey: humanReviewKeys.run(identity.userId, waiting ?? "", run.jobId),
    queryFn: () => fetchRunHumanReview(run.jobId),
    enabled: waiting !== null, staleTime: Infinity,
  });
  useHumanReviewEvents(waiting ?? "", waiting !== null);
  const resolve = useMutation({
    mutationFn: async () => {
      const entry = await fetchRunHumanReview(run.jobId);
      if (!entry.canReview || entry.state !== "ready" || entry.presentationId) return entry;
      return openHumanReview(entry.groupId, entry.taskId);
    },
    onSuccess: (review) => {
      // The reader is Edit-only; a View reader is pointed at the trial Outputs view instead.
      const reads = review.canReview && Boolean(review.presentationId);
      if (!reads) client.setQueryData(humanReviewKeys.run(identity.userId, review.groupId, run.jobId), review);
      setWaiting(reads ? null : review.groupId);
      setOpened(reads ? review : null);
    },
  });
  const item = run.taskId && !ACTIVE_RUN_STATUSES.has(run.status) ? {
    label: resolve.isPending ? "Opening review…" : "Review task outputs",
    disabled: resolve.isPending,
    onSelect: () => { setWaiting(null); resolve.mutate(); },
  } : null;
  const failure = resolve.error ? (resolve.error instanceof Error ? resolve.error.message : "Review failed to open") : undefined;
  const refetchFailure = live.error instanceof Error ? live.error.message : undefined;
  const notice = failure ?? refetchFailure ?? (waiting !== null && live.data ? reviewNotice(live.data) : undefined);
  const view = <>
    {notice ? <span role="status" className="text-[11px] text-muted">{notice}</span> : null}
    {opened ? createPortal(<HumanReviewDialog key={`${opened.groupId}/${opened.taskId}`} review={opened}
      taskName={run.taskName ?? `Task ${opened.taskId.slice(0, 8)}`}
      devUserId={identity.userId} onClose={() => setOpened(null)} onSaved={(next) => {
        // Take the reader's next round only while its dialog is still the one open.
        setOpened((current) => current?.groupId === opened.groupId && current.taskId === opened.taskId
          && current.presentationId === opened.presentationId ? next : current);
      }} />, document.body) : null}
  </>;
  return { item, view };
}

/** Give the full reader a focus-contained surface over the runs table. */
function HumanReviewDialog({ review, taskName, devUserId, onClose, onSaved }: {
  review: HumanReview; taskName: string; devUserId: string; onClose: () => void;
  onSaved: (review: HumanReview) => void;
}) {
  const ref = useRef<HTMLElement>(null);
  useRestoreFocus();
  useHumanReviewEvents(review.groupId, true);
  useEffect(() => { ref.current?.focus(); }, []);
  return <div className="fixed inset-0 z-50 overflow-auto bg-black/50 p-3 sm:p-6">
    <section ref={ref} role="dialog" aria-modal="true" aria-label={`Review ${taskName}`} tabIndex={-1}
      className="mx-auto max-w-7xl rounded bg-surface p-3 text-foreground shadow-xl outline-none" onKeyDown={(event) => {
        if (event.key === "Escape") { event.stopPropagation(); onClose(); } trapTab(event, ref.current);
      }}>
      <h2 className="break-words font-medium">{taskName}</h2>
      <p className="text-xs text-muted">Round {review.roundNumber ?? 1} · runs across run groups · task {review.taskId.slice(0, 8)}</p>
      <HumanReviewReader initialReview={review} devUserId={devUserId} onClose={onClose} onSaved={onSaved} />
    </section>
  </div>;
}
