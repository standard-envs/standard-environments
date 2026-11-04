"use client";

import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { liveSubject, useLiveSubjects } from "@/lib/live-events";

import { Chip } from "@/components/ui/chip";
import { isActiveStatus } from "@/data/client";
import { judgeName } from "@/data/analysis-stats";
import { fetchTrialGradings, type TrialGrading } from "@/data/trial-stream";

const PURPOSE_LABELS: Record<TrialGrading["purpose"], string> = {
  original: "launch judge",
  replace: "regrade",
  additional: "another judge",
};

/** Every grading of this run, the counted one first; shown only once a run has more than one. */
export function TrialGradings({ trialId, devUserId }: { trialId: string; devUserId: string }) {
  const queryKey = ["trial", trialId, "gradings", devUserId];
  const gradings = useQuery({
    queryKey,
    queryFn: ({ signal }) => fetchTrialGradings(trialId, signal),
  });
  // A queued or running grading re-reads when its job moves or its grade lands on the trial.
  const moving = (gradings.data ?? []).filter((g) => isActiveStatus(g.job_status));
  useLiveSubjects([moving.length > 0 && liveSubject.trial(trialId),
    ...moving.map((g) => liveSubject.job(g.job_id))], queryKey);
  if (gradings.isError) {
    return <p role="alert" className="border-t border-border-soft px-3.5 py-3 text-xs text-warn">Other gradings of this run could not be loaded.</p>;
  }
  if (!gradings.data || gradings.data.length < 2) return null;
  return (
    <section aria-label="Gradings of this run" className="border-t border-border-soft px-3.5 py-3">
      <h3 className="text-xs font-semibold">Gradings of this run</h3>
      <p className="mt-1 text-xs text-muted">Only the counted grade scores the run; other judges&apos; grades sit beside it.</p>
      <table className="mt-2 w-full text-left text-xs">
        <thead><tr className="text-muted"><th className="py-1">Judge</th><th>Kind</th><th>Reward</th><th>Criteria passed</th><th>Status</th></tr></thead>
        <tbody>{gradings.data.map((grading) => {
          const scored = grading.criterion_results.filter((c) => c.status === "scored" && c.score != null);
          return (
            <tr key={grading.trial_id ?? grading.job_id} className="border-t border-border-soft">
              <td className="py-1.5">
                {grading.trial_id === null || grading.trial_id === trialId ? judgeName(grading.judge) : <Link className="text-accent" href={`/trials/${grading.trial_id}`}>{judgeName(grading.judge)}</Link>}
              </td>
              <td>{grading.counted ? <><Chip tone="ok">counted</Chip>{" "}</> : null}{PURPOSE_LABELS[grading.purpose]}</td>
              <td className="font-mono">{grading.reward == null ? "—" : grading.reward.toFixed(2)}</td>
              <td>{scored.length ? `${scored.filter((c) => c.score! >= 1).length} of ${scored.length}` : "—"}</td>
              <td>{grading.job_status ?? "—"}</td>
            </tr>
          );
        })}</tbody>
      </table>
    </section>
  );
}
