/** A launch's declared machine-result role and the saved human preference on its output. */

import { z } from "zod";
import { MACHINE_RESULT_ROLES, type MachineResultRole } from "@/contracts/atif";

/** `execution_integrity`: the grader only checks the run worked; people rank the outputs. */
export const machineResultRoleSchema = z.enum(MACHINE_RESULT_ROLES);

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

/** An integrity check passes at 1; a mean short of it keeps its number. */
export function integrityLabel(reward: number): string {
  return reward >= 1 ? "passed" : reward <= 0 ? "failed" : reward.toFixed(2);
}

/** What a reward cell reads for a run whose grader checks integrity only; null keeps the
 *  score. With no round to show the run, it names the integrity result from *reward*. */
export function preferenceLabel(
  preference: HumanPreference | null | undefined, reward: number | null = null,
): string | null {
  if (!preference || !ranksByPreference(preference.role)) return null;
  if (!preference.reviewEnabled) return reward === null ? null : `Integrity ${integrityLabel(reward)}`;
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
