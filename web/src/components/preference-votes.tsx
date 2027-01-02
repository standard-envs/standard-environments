"use client";

import { PersonName } from "@/components/person-name";
import { RowLink } from "@/components/ui/row-link";
import { useQuery } from "@tanstack/react-query";

import { fetchTrialHumanReview, humanReviewKeys, type VotedRun } from "@/data/human-reviews-client";
import { usePersonNames } from "@/data/person-names-hooks";
import { decisionLabel } from "@/lib/human-preference";
import { useIdentity } from "@/lib/identity";
import { displayModelName } from "@/lib/self-hosted";
import { modelOrFallback } from "@/lib/team-run";
import { formatViewerTimestamp } from "@/lib/utils";

/** One run's saved votes, read when its preference cell opens; the trial page's
 *  Human preference section reads the same entry. */
export function usePreferenceVotes(trialId: string | null, open: boolean) {
  const { identity } = useIdentity();
  // Review note: read again on every open, even from a fresh cache, and after the reader's
  // own save; a peer's later vote shows on the next open, with no timer.
  return useQuery({
    queryKey: humanReviewKeys.trial(identity.userId, trialId ?? ""),
    queryFn: ({ signal }) => fetchTrialHumanReview(trialId as string, signal),
    enabled: open && trialId !== null,
    refetchOnMount: "always",
  });
}

/** A run a vote names, as its harness with version. */
export function reviewedHarness(run: VotedRun): string {
  return run.agent_version ? `${run.agent} ${run.agent_version}` : run.agent;
}

/** The runs a vote or the winner names, as harness and model, the model linked to its trial.
 *  A team run with no model links its harness instead. */
export function ReviewedRuns({ runs }: { runs: readonly VotedRun[] }) {
  if (runs.length === 0) return <>—</>;
  return <>{runs.map((run, index) => {
    const model = modelOrFallback(run.agent, displayModelName(run.model), "no model");
    return <span key={run.trial_id}>
      {index > 0 ? " + " : null}{model === null ? null : `${reviewedHarness(run)} · `}<RowLink href={`/trials/${run.trial_id}`} className="underline"
        onClick={(event) => event.stopPropagation()}>{model ?? reviewedHarness(run)}</RowLink>
    </span>;
  })}</>;
}

/** The votes a preference cell opens, as a row spanning *colSpan* columns: one line per
 *  reviewer's current decision with the runs it chose, then the winner so far. */
export function PreferenceVotesRow({ trialId, colSpan }: { trialId: string; colSpan: number }) {
  const votes = usePreferenceVotes(trialId, true);
  const reviewers = usePersonNames(votes.data?.decisions.map(/** The reviewer behind one decision. */ (decision) => decision.reviewer_id) ?? []);
  return (
    <tr className="border-b border-border-soft bg-elev" data-preference-votes={trialId}>
      <td colSpan={colSpan} className="border-l-2 border-border py-2 pl-6 pr-3 text-xs">
        {votes.isError ? <span role="alert" className="text-warn">Votes could not be loaded.</span>
          : !votes.data ? <span className="text-faint">Loading votes…</span>
          : <table className="w-full text-left" aria-label="Votes">
            <thead><tr>
              <th className="py-1 font-sans font-bold text-text">Reviewer</th><th className="font-sans font-bold text-text">Round</th>
              <th className="font-sans font-bold text-text">Decision</th><th className="font-sans font-bold text-text">Preferred</th><th className="font-sans font-bold text-text">Saved</th>
            </tr></thead>
            <tbody>
              {votes.data.decisions.map((decision) => <tr key={`${decision.round_number}/${decision.reviewer_id}`}>
                <td className="py-1"><PersonName person={reviewers.data?.get(decision.reviewer_id)} settled={reviewers.isSuccess} /></td>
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
                {/* Review note: standings span every round, so these rounds' decisions cannot
                    tell "none chosen" from "a leader you cannot open"; this is true of both. */}
                <td colSpan={2}>No winner you can open</td><td />
              </tr>}
            </tbody>
          </table>}
      </td>
    </tr>
  );
}
