import type { TrialSummary } from "@/contracts";

/** The newest cached trial for the selected agent; callers provide newest first. */
export function latestCachedTrialForAgent(
  trials: readonly TrialSummary[],
  agent: string,
): TrialSummary | undefined {
  if (!agent) return undefined;
  return trials.find((trial) => trial.agent === agent);
}
