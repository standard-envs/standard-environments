/** A launch's declared machine-result role and the saved human preference on its output. */

import { z } from "zod";

/** `execution_integrity`: the grader only checks the run worked; people rank the outputs. */
export const machineResultRoleSchema = z.enum(["task_score", "execution_integrity"]);
export type MachineResultRole = z.infer<typeof machineResultRoleSchema>;

/** Whether a launch's people, not its grader, rank its outputs. */
export function ranksByPreference(role: MachineResultRole | null | undefined): boolean {
  return role === "execution_integrity";
}

export const humanPreferenceWireSchema = z.object({
  machine_result_role: machineResultRoleSchema,
  review_enabled: z.boolean().default(false),
  preferred_count: z.number().int().nonnegative(),
  decided_count: z.number().int().nonnegative(),
});

export interface HumanPreference {
  readonly role: MachineResultRole;
  /** Whether people review the launch's outputs; a task can opt out and keep its role. */
  readonly reviewEnabled: boolean;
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
    ? {
      role: wire.machine_result_role, reviewEnabled: wire.review_enabled,
      preferred: wire.preferred_count, decided: wire.decided_count,
    }
    : null;
}

/** What a reward cell reads for a run whose grader checks integrity only; null keeps the score. */
export function preferenceLabel(preference: HumanPreference | null | undefined): string | null {
  if (!preference || !ranksByPreference(preference.role) || !preference.reviewEnabled) return null;
  return preference.decided === 0
    ? "Awaiting review"
    : `Preferred ${preference.preferred} of ${preference.decided}`;
}

/** The one trial a run's preference can link to: a run holding several counts across them. */
export function soleTrialId(trialIds: readonly string[]): string | null {
  return trialIds.length === 1 ? trialIds[0]! : null;
}

/** The trial page section a preference cell links to. */
export function preferenceHref(trialId: string): string {
  return `/trials/${trialId}#human-preference`;
}
