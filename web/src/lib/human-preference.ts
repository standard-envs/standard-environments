/** A launch's declared machine-result role and the saved human preference on its output. */

import { z } from "zod";

export const humanPreferenceWireSchema = z.object({
  machine_result_role: z.enum(["task_score", "execution_integrity"]),
  preferred_count: z.number().int().nonnegative(),
  decided_count: z.number().int().nonnegative(),
});

export interface HumanPreference {
  /** `execution_integrity`: the grader only checks the run worked; people rank the outputs. */
  readonly role: "task_score" | "execution_integrity";
  /** Saved decisions that chose this output, as the favorite or in a tie. */
  readonly preferred: number;
  /** Saved decisions on rounds showing this output; a skip judges nothing. */
  readonly decided: number;
}

/** Read the API's `human_preference`; null when no run group launched the run. */
export function humanPreferenceFromWire(
  wire: z.infer<typeof humanPreferenceWireSchema> | null | undefined,
): HumanPreference | null {
  return wire
    ? { role: wire.machine_result_role, preferred: wire.preferred_count, decided: wire.decided_count }
    : null;
}

/** What a reward cell reads for a run whose grader checks integrity only; null keeps the score. */
export function preferenceLabel(preference: HumanPreference | null | undefined): string | null {
  if (preference?.role !== "execution_integrity") return null;
  return preference.decided === 0
    ? "Awaiting review"
    : `Preferred ${preference.preferred} of ${preference.decided}`;
}

/** The trial page section a preference cell links to. */
export function preferenceHref(trialId: string): string {
  return `/trials/${trialId}#human-preference`;
}
