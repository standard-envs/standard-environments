"use client";

import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useHumanReviewEvents } from "@/lib/use-human-review-events";
import { trapTab, useRestoreFocus } from "@/lib/modal-focus";
import {
  fetchGroupHumanReviews, humanReviewKeys, openHumanReview, type HumanReview,
} from "@/data/human-reviews-client";
import { HumanReviewReader } from "./human-review-reader";

const STATE_LABELS: Record<string, string> = {
  collecting_runs: "Collecting runs", waiting_for_artifacts: "Waiting for retained artifacts",
  awaiting_preparation: "Ready to prepare", preparing: "Preparing documents", ready: "Ready",
  insufficient_eligible_outputs: "Insufficient eligible outputs", invalid_evidence: "Invalid evidence",
  failed_preparation: "Preparation failed", unavailable: "Evidence unavailable", absent: "No review contract",
};

/** Keep each task review nested beneath the iteration group that froze its inputs and outputs. */
export function HumanReviewGroup({ devUserId, groupId, taskNames }: {
  devUserId: string; groupId: string; taskNames: ReadonlyMap<string, string | null | undefined>;
}) {
  const queryClient = useQueryClient();
  const revoked = useHumanReviewEvents(groupId, true);
  const [opened, setOpened] = useState<HumanReview | null>(null);
  const readiness = useQuery({ queryKey: humanReviewKeys.group(devUserId, groupId),
    queryFn: ({ signal }) => fetchGroupHumanReviews(groupId, signal), retry: false,
    refetchOnWindowFocus: false, enabled: !revoked,
  });
  const open = useMutation({ mutationFn: (taskId: string) => openHumanReview(groupId, taskId), onSuccess: (next) => {
    if (next.presentationId) setOpened(next);
    void queryClient.invalidateQueries({ queryKey: humanReviewKeys.group(devUserId, groupId), exact: true });
  } });
  const tasks = readiness.data?.tasks.filter((task) => task.supported) ?? [];
  const reviewed = tasks.filter((task) => task.reviewed).length;
  if (revoked && opened !== null) setOpened(null);
  if (opened !== null && readiness.data && !tasks.some((task) => task.taskId === opened.taskId)) setOpened(null);
  if (revoked) return <p role="alert" className="text-err">Access to this group is no longer available.</p>;
  if (readiness.error) return <p role="alert" className="text-err">Human review: {readiness.error.message}</p>;
  if (!tasks.length) return null;
  return <section aria-label="Group human review" className="mt-2 rounded border border-border p-2">
    <details><summary className="cursor-pointer text-accent">Review outputs · {reviewed} reviewed / {tasks.length} tasks</summary>
      <p className="my-2 text-xs text-muted">This group is one refinement iteration: each selected model runs once per task. After judging, edit the prompt, skill, source or settings, refresh and reimport changed task data, then create a new group. Earlier groups keep their evidence and decisions.</p>
      <p className="text-xs text-muted">{tasks.length - reviewed} remaining · {tasks.reduce((sum, task) => sum + task.eligibleCount, 0)} eligible / {tasks.reduce((sum, task) => sum + task.intendedCount, 0)} intended outputs · {tasks.reduce((sum, task) => sum + task.unavailableCount, 0)} unavailable</p>
      {!readiness.data?.canReview ? <p className="mt-2 text-xs text-muted">View access is read-only. Inspect retained documents in the trial Outputs view; Edit access is required to open a personal review.</p> : null}
      <ul className="mt-2 grid gap-2">{tasks.map((task) => <li key={task.taskId} className="border-t border-border pt-2">
        <Link href={`/tasks/${task.taskId}`} className="block break-words text-xs hover:underline">{taskNames.get(task.taskId) ?? `Task ${task.taskId.slice(0, 8)}`}</Link>
        <span className="block text-xs text-muted">{STATE_LABELS[task.state] ?? task.state.replaceAll("_", " ")} · {task.eligibleCount}/{task.intendedCount} eligible · {task.unavailableCount} unavailable{task.reviewed ? " · Decision saved" : ""}</span>
        {task.coverage.filter((item) => item.reason).map((item, index) => <p key={index} className="text-xs text-warn">{item.count} {item.state}: {item.reason}</p>)}
        <button type="button" className="mt-1 rounded border border-border px-2 py-1 text-accent disabled:opacity-40"
          disabled={open.isPending || !readiness.data?.canReview || !["ready", "awaiting_preparation"].includes(task.state)} onClick={() => open.mutate(task.taskId)}>
          {open.isPending && open.variables === task.taskId ? "Opening…" : task.reviewed ? "Open saved review" : "Review task outputs"}
        </button>
        {task.eligibleCount < 2 ? <p className="text-xs text-muted">At least two eligible outputs are required to vote. Inspect available documents in the trial Outputs view.</p> : null}
      </li>)}</ul>
      {open.error ? <p role="alert" className="mt-2 text-err">{open.error.message}</p> : null}
    </details>
    {opened ? createPortal(<HumanReviewDialog key={`${groupId}/${opened.taskId}`} review={opened} devUserId={devUserId}
      taskName={taskNames.get(opened.taskId) ?? `Task ${opened.taskId.slice(0, 8)}`} onClose={() => setOpened(null)} onSaved={(next) => {
        setOpened((current) => current?.groupId === opened.groupId && current.taskId === opened.taskId
          && current.presentationId === opened.presentationId ? next : current);
        void queryClient.invalidateQueries({ queryKey: humanReviewKeys.group(devUserId, groupId), exact: true });
      }} />, document.body) : null}
  </section>;
}

/** Give the full reader a focus-contained surface while preserving the group as its navigation parent. */
function HumanReviewDialog({ review, devUserId, taskName, onClose, onSaved }: {
  review: HumanReview; devUserId: string; taskName: string; onClose: () => void; onSaved: (review: HumanReview) => void;
}) {
  const ref = useRef<HTMLElement>(null);
  useRestoreFocus();
  useEffect(() => { ref.current?.focus(); }, []);
  return <div className="fixed inset-0 z-50 overflow-auto bg-black/50 p-3 sm:p-6">
    <section ref={ref} role="dialog" aria-modal="true" aria-label={`Review ${taskName}`} tabIndex={-1}
      className="mx-auto max-w-7xl rounded bg-surface p-3 text-foreground shadow-xl outline-none" onKeyDown={(event) => {
        if (event.key === "Escape") { event.stopPropagation(); onClose(); } trapTab(event, ref.current);
      }}>
      <h2 className="break-words font-medium">{taskName}</h2>
      <p className="text-xs text-muted">Run group {review.groupId.slice(0, 8)} · frozen task {review.taskId.slice(0, 8)}</p>
      <HumanReviewReader initialReview={review} devUserId={devUserId} onClose={onClose} onSaved={onSaved} />
    </section>
  </div>;
}
