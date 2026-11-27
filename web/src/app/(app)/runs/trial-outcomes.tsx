import { RowLink } from "@/components/ui/row-link";

import { FourRowScroll } from "@/components/four-row-scroll";
import type { TrialOutcomeCounts, VoidTrial } from "@/data/run-groups-client";

/** The non-empty outcome classes of a task or job, e.g. "3 scored · 2 void". */
export function outcomeSummary(counts: TrialOutcomeCounts | null | undefined): string {
  // Review finding (prefer strict null comparison) shown invalid: `== null` is the
  // web codebase idiom for nullish values and passes this file's eqeqeq rule.
  if (counts == null) return "";
  return (["scored", "void", "unscored", "failed"] as const)
    .filter((key) => counts[key] > 0)
    .map((key) => `${counts[key]} ${key}`)
    .join(" · ");
}

/** Each void or failed trial as a link to its trial page, with its exception type. */
export function VoidTrialLinks({ trials }: { readonly trials: readonly VoidTrial[] }) {
  if (trials.length === 0) return null;
  return (
    <div className="mt-0.5">
    <FourRowScroll label="Void trials" rowSelector=":scope > ul > li">
    <ul aria-label="Void trials" className="grid gap-0.5 text-[10.5px]">
      {trials.map((trial) => (
        <li key={trial.trialId} className="flex flex-wrap gap-2">
          <RowLink href={`/trials/${trial.trialId}`} className="text-warn hover:underline">
            {trial.outcome} trial {trial.trialId.slice(0, 8)}
          </RowLink>
          <span className="text-muted">{trial.exceptionType ?? "no exception recorded"}</span>
          {trial.rerun ? <span className="text-faint">rerun started</span> : null}
          {trial.regraded ? <span className="text-faint">regraded</span> : null}
          {trial.regrade && !trial.rerun && !trial.regraded ? (
            <span className="text-faint">agent finished: regrade from its trial page</span>
          ) : null}
        </li>
      ))}
    </ul>
    </FourRowScroll>
    </div>
  );
}
