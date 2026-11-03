"use client";

import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { fetchJob } from "@/data/client";
import { queryKeys } from "@/data/hooks";
import {
  fetchTrialHumanReview,
  humanReviewKeys,
  type TrialHumanReview,
} from "@/data/human-reviews-client";
import type { MachineResultRole } from "@/contracts/atif";
import { humanPreferenceFromWire, preferenceLabel, ranksByPreference } from "@/lib/human-preference";
import { formatViewerTimestamp } from "@/lib/utils";

import { useRunHumanReview, type ReviewedRun } from "./human-review-run";

type Decision = TrialHumanReview["decisions"][number];

/** How one reviewer's decision treated this output, not the round's other outputs. */
export function decisionLabel({ outcome, chosen }: Pick<Decision, "outcome" | "chosen">): string {
  if (outcome === "favorite") return chosen ? "Favorite" : "Chose another output";
  if (outcome === "tie") return chosen ? "Tied best" : "Tie between other outputs";
  return outcome === "none" ? "None acceptable" : "Skipped";
}

/** Every saved decision on this trial's output, for a launch whose grader checks only
 *  that the run worked and that people will review (*role*, *reviewEnabled*: the trial read). */
export function TrialHumanPreference({ trialId, role, reviewEnabled, taskId, taskName, devUserId }: {
  trialId: string; role: MachineResultRole | null | undefined; reviewEnabled: boolean | undefined;
  taskId: string | null; taskName: string | null; devUserId: string;
}) {
  const integrity = ranksByPreference(role) && reviewEnabled === true;
  // Review note: read on each visit and after the reader's own save; a peer's save or a
  // later preparation shows on the next visit, since derived reads may lag (2026-11-02).
  const read = useQuery({
    queryKey: humanReviewKeys.trial(devUserId, trialId),
    queryFn: ({ signal }) => fetchTrialHumanReview(trialId, signal),
    enabled: integrity,
  });
  const preference = humanPreferenceFromWire(read.data?.human_preference);
  const jobId = read.data?.job_id ?? null;
  const job = useQuery({
    queryKey: queryKeys.job(jobId ?? "", devUserId),
    queryFn: () => fetchJob(jobId as string),
    enabled: integrity && jobId !== null && preference?.reviewEnabled === true,
  });
  if (!integrity) return null;
  if (read.isError) {
    return <p role="alert" className="border-t border-border-soft px-3.5 py-3 text-xs text-warn">Saved review decisions could not be loaded.</p>;
  }
  // A launch that opted out of review keeps its role, but no round will judge it.
  if (!read.data || !preference?.reviewEnabled) return null;
  return (
    <section id="human-preference" aria-label="Human preference" className="border-t border-border-soft px-3.5 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-xs font-semibold">Human preference</h3>
        <span className="font-mono text-xs text-muted">{preferenceLabel(preference)}</span>
        <div className="flex-1" />
        {jobId && job.data ? (
          <OpenReview run={{ jobId, taskId, taskName, status: job.data.status }} />
        ) : null}
      </div>
      <p className="mt-1 text-xs text-muted">
        This launch&apos;s grader checks only that the run worked; people rank the outputs. Each row is one reviewer&apos;s current decision on a round that showed this output.
      </p>
      {read.data.decisions.length === 0 ? (
        <p className="mt-2 text-xs text-faint">No decisions saved yet.</p>
      ) : (
        <table className="mt-2 w-full text-left text-xs">
          <thead><tr className="text-muted"><th className="py-1">Reviewer</th><th>Round</th><th>Shown as</th><th>Decision</th><th>Saved</th></tr></thead>
          <tbody>{read.data.decisions.map((decision) => (
            <tr key={`${decision.round_number}/${decision.reviewer_id}`} className="border-t border-border-soft">
              <td className="py-1.5 font-mono">{decision.reviewer_id}</td>
              <td>{decision.round_number}</td>
              <td>Candidate {decision.label}</td>
              <td className={decision.chosen ? "text-ok" : undefined}>{decisionLabel(decision)}</td>
              <td><time dateTime={decision.saved_at} suppressHydrationWarning>{formatViewerTimestamp(decision.saved_at)}</time></td>
            </tr>
          ))}</tbody>
        </table>
      )}
    </section>
  );
}

/** The run menu's review entry as a button: it opens this task's newest round. */
function OpenReview({ run }: { run: ReviewedRun }) {
  const review = useRunHumanReview(run);
  if (!review.item) return null;
  return (
    <>
      <Button variant="ghost" size="sm" disabled={review.item.disabled} onClick={review.item.onSelect}>
        {review.item.label}
      </Button>
      {review.view}
    </>
  );
}
