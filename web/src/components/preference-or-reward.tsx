import Link from "next/link";
import type { ReactNode } from "react";

import { preferenceHref, preferenceLabel, type HumanPreference } from "@/lib/human-preference";

/** A reward cell: an execution-integrity run reads its saved human preference, linked
 *  to the trial's decisions, or its integrity result (from *reward*) when no round can
 *  show it, in a neutral colour; every other run keeps *children*. */
export function PreferenceOrReward({ preference, trialId, reward, children }: {
  preference: HumanPreference | null | undefined; trialId: string | null | undefined;
  reward: number | null | undefined; children: ReactNode;
}) {
  const label = preferenceLabel(preference, reward ?? null);
  if (label === null) return <>{children}</>;
  // Only a reviewed run has the trial's Human preference section to link to.
  return trialId && preference?.reviewEnabled ? (
    <Link href={preferenceHref(trialId)} className="text-text underline decoration-dotted" onClick={(event) => event.stopPropagation()}>
      {label}
    </Link>
  ) : <span className="text-text">{label}</span>;
}
