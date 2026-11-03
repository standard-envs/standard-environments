/** A launch's declared machine-result role and the saved human preference on its output. */

import { z } from "zod";
import { MACHINE_RESULT_ROLES, type MachineResultRole } from "@/contracts/atif";

/** A reviewer's categorical decision on a round: one favorite, a tie, none acceptable, or a skip. */
export const humanReviewOutcomeSchema = z.enum(["favorite", "tie", "none", "skip"]);
export type HumanReviewOutcome = z.infer<typeof humanReviewOutcomeSchema>;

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
  leading: z.boolean().default(false),
});

export interface HumanPreference {
  readonly role: MachineResultRole;
  /** Whether people review the launch's outputs; a task can opt out and keep its role. */
  readonly reviewEnabled: boolean;
  /** Saved decisions that chose this output, as the favorite or in a tie. */
  readonly preferred: number;
  /** Saved decisions on rounds showing this output; a skip judges nothing. */
  readonly decided: number;
  /** Whether this output holds the most votes so far in its task's review; ties all lead. */
  readonly leading: boolean;
}

/** Read the API's `human_preference`; null when no run group launched the run. */
export function humanPreferenceFromWire(
  wire: z.infer<typeof humanPreferenceWireSchema> | null | undefined,
): HumanPreference | null {
  return wire
    ? {
      role: wire.machine_result_role, reviewEnabled: wire.review_enabled,
      preferred: wire.preferred_count, decided: wire.decided_count, leading: wire.leading,
    }
    : null;
}

/** One configuration's runs read together: their votes summed, leading when any run
 *  leads; undefined unless every run ranks by preference, so the row keeps its score. */
export function combinedPreference(
  preferences: readonly (HumanPreference | null | undefined)[],
): HumanPreference | undefined {
  const ranked = preferences.filter(isRanked);
  if (ranked.length === 0 || ranked.length !== preferences.length) return undefined;
  return {
    role: "execution_integrity",
    reviewEnabled: ranked.some((p) => p.reviewEnabled),
    preferred: ranked.reduce((sum, p) => sum + p.preferred, 0),
    decided: ranked.reduce((sum, p) => sum + p.decided, 0),
    leading: ranked.some((p) => p.leading),
  };
}

/** Whether a run's preference ranks by votes rather than by its grader's score. */
function isRanked(preference: HumanPreference | null | undefined): preference is HumanPreference {
  return ranksByPreference(preference?.role);
}

/** Whether a preference cell has votes to open: a reviewed output with a decision saved. */
export function hasVotes(preference: HumanPreference | null | undefined): boolean {
  return isRanked(preference) && preference.reviewEnabled && preference.decided > 0;
}

/** How one reviewer's decision treated this output, not the round's other outputs. */
export function decisionLabel({ outcome, chosen }: { outcome: HumanReviewOutcome; chosen: boolean }): string {
  if (outcome === "favorite") return chosen ? "Favorite" : "Chose another output";
  if (outcome === "tie") return chosen ? "Tied best" : "Tie between other outputs";
  return outcome === "none" ? "None acceptable" : "Skipped";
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
    : `Preferred ${preference.preferred} of ${preference.decided}${preference.leading ? " · Leading" : ""}`;
}

/** The one trial a run's preference can link to: a run holding several counts across them. */
export function soleTrialId(trialIds: readonly string[]): string | null {
  return trialIds.length === 1 ? trialIds[0]! : null;
}

/** The trial page section a preference cell links to. */
export function preferenceHref(trialId: string): string {
  return `/trials/${trialId}#human-preference`;
}
