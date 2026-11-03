import Link from "next/link";
import type { ReactNode } from "react";

import { preferenceHref, preferenceLabel, type HumanPreference } from "@/lib/human-preference";

/** A reward cell: an execution-integrity run reads its saved human preference, linked
 *  to the trial's decisions, in a neutral colour; every other run keeps *children*. */
export function PreferenceOrReward({ preference, trialId, children }: {
  preference: HumanPreference | null | undefined; trialId: string | null | undefined; children: ReactNode;
}) {
  const label = preferenceLabel(preference);
  if (label === null) return <>{children}</>;
  return trialId ? (
    <Link href={preferenceHref(trialId)} className="text-text underline decoration-dotted" onClick={(event) => event.stopPropagation()}>
      {label}
    </Link>
  ) : <span className="text-text">{label}</span>;
}
