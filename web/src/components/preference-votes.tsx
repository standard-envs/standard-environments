"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";

import { fetchTrialHumanReview, humanReviewKeys, type TrialHumanReview, type VotedRun } from "@/data/human-reviews-client";
import { useIdentity } from "@/lib/identity";
import { displayModelName } from "@/lib/self-hosted";
import { formatViewerTimestamp } from "@/lib/utils";

import { decisionLabel } from "./trial-human-preference";

/** One run's saved votes, read when its preference cell opens; the trial page's
 *  Human preference section reads the same entry. */
export function usePreferenceVotes(trialId: string | null, open: boolean) {
  const { identity } = useIdentity();
  // Review note: like the trial section, this reads on open and after the reader's own
  // save; a peer's later vote shows on the next open, since derived reads may lag.
  return useQuery({
    queryKey: humanReviewKeys.trial(identity.userId, trialId ?? ""),
    queryFn: ({ signal }) => fetchTrialHumanReview(trialId as string, signal),
    enabled: open && trialId !== null,
  });
}

/** A run a vote names, as its harness with version. */
export function reviewedHarness(run: VotedRun): string {
  return run.agent_version ? `${run.agent} ${run.agent_version}` : run.agent;
}

/** What the winner-so-far line says when no leader can be named: none chosen yet, or
 *  a leader the reader cannot open. */
export function noWinnerLabel(review: TrialHumanReview): string {
  const chosen = review.decisions.some((d) => d.outcome === "favorite" || d.outcome === "tie");
  return chosen ? "Not a run you can open" : "No output chosen yet";
}

/** The runs a vote or the winner names, as harness and model, the model linked to its trial. */
export function ReviewedRuns({ runs }: { runs: readonly VotedRun[] }) {
  if (runs.length === 0) return <>—</>;
  return <>{runs.map((run, index) => <span key={run.trial_id}>
    {index > 0 ? " + " : null}{reviewedHarness(run)} · <Link href={`/trials/${run.trial_id}`} className="underline"
      onClick={(event) => event.stopPropagation()}>{displayModelName(run.model) ?? "no model"}</Link>
  </span>)}</>;
}

/** The votes a preference cell opens, as a row spanning *colSpan* columns: one line per
 *  reviewer's current decision with the runs it chose, then the winner so far. */
export function PreferenceVotesRow({ trialId, colSpan }: { trialId: string; colSpan: number }) {
  const votes = usePreferenceVotes(trialId, true);
  return (
    <tr className="border-b border-border-soft bg-elev" data-preference-votes={trialId}>
      <td colSpan={colSpan} className="border-l-2 border-border py-2 pl-6 pr-3 text-xs">
        {votes.isError ? <span role="alert" className="text-warn">Votes could not be loaded.</span>
          : !votes.data ? <span className="text-faint">Loading votes…</span>
          : <table className="w-full text-left" aria-label="Votes">
            <thead><tr className="text-faint">
              <th className="py-1 font-normal">Reviewer</th><th className="font-normal">Round</th>
              <th className="font-normal">Decision</th><th className="font-normal">Preferred</th><th className="font-normal">Saved</th>
            </tr></thead>
            <tbody>
              {votes.data.decisions.map((decision) => <tr key={`${decision.round_number}/${decision.reviewer_id}`}>
                <td className="py-1 font-mono">{decision.reviewer_id}</td>
                <td>Round {decision.round_number}</td>
                <td className={decision.chosen ? "text-ok" : undefined}>{decisionLabel(decision)}</td>
                <td><ReviewedRuns runs={decision.chosen_runs} /></td>
                <td><time dateTime={decision.saved_at} suppressHydrationWarning>{formatViewerTimestamp(decision.saved_at)}</time></td>
              </tr>)}
              {votes.data.leaders.length > 0 ? votes.data.leaders.map((leader, index) => (
                <tr key={leader.trial_id} className={index === 0 ? "border-t border-border-soft" : undefined}>
                  <td className="py-1 text-faint">Winner so far</td><td />
                  <td>Preferred {leader.preferred_count} of {leader.decided_count}</td>
                  <td><ReviewedRuns runs={[leader]} /></td><td />
                </tr>
              )) : <tr className="border-t border-border-soft">
                <td className="py-1 text-faint">Winner so far</td><td />
                <td colSpan={2}>{noWinnerLabel(votes.data)}</td><td />
              </tr>}
            </tbody>
          </table>}
      </td>
    </tr>
  );
}
