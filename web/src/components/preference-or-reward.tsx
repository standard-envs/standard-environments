import Link from "next/link";
import type { ReactNode } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";

import { hasVotes, preferenceHref, preferenceLabel, type HumanPreference } from "@/lib/human-preference";

/** A reward cell: an execution-integrity run reads its saved human preference, which
 *  opens its votes when the table passes *votes*, or its integrity result (from *reward*)
 *  when no round can show it, in a neutral colour; every other run keeps *children*. */
export function PreferenceOrReward({ preference, trialId, reward, votes, children }: {
  preference: HumanPreference | null | undefined; trialId: string | null | undefined;
  reward: number | null | undefined; votes?: { shown: boolean; onToggle: () => void };
  children: ReactNode;
}) {
  const label = preferenceLabel(preference, reward ?? null);
  if (label === null) return <>{children}</>;
  // An open row keeps its close control even after a revision leaves no judged vote.
  if (votes && trialId && (hasVotes(preference) || votes.shown)) {
    return (
      <button type="button" className="inline-flex items-start gap-1 text-left text-text underline decoration-dotted"
        aria-expanded={votes.shown} aria-label={`${label}: ${votes.shown ? "hide" : "show"} votes`}
        onClick={(event) => { event.stopPropagation(); votes.onToggle(); }}>
        {votes.shown ? <ChevronDown size={12} className="mt-1 shrink-0" aria-hidden /> : <ChevronRight size={12} className="mt-1 shrink-0" aria-hidden />}
        {label}
      </button>
    );
  }
  // Only a reviewed run has the trial's Human preference section to link to.
  return trialId && preference?.reviewEnabled ? (
    <Link href={preferenceHref(trialId)} className="text-text underline decoration-dotted" onClick={(event) => event.stopPropagation()}>
      {label}
    </Link>
  ) : <span className="text-text">{label}</span>;
}
