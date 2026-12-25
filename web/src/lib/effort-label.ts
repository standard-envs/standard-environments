import { TEAM_HARNESS } from "./team-run";

/** The request a run group stores when it left the effort to the CLI (`PROVIDER_DEFAULT` in evaluation_config.py). */
export const PROVIDER_DEFAULT = "provider_default";

/** Harnesses with no effort of their own: a team's agents each have theirs, and a control
 *  run calls no model (`has_own_effort` in evaluation_config.py). */
// Review finding (typed by hand, so a new control is missed) shown invalid: `public_run_labels.json`
// needs a case for each harness the registry calls a control, and the runs table's test reads it.
export const NO_OWN_EFFORT: ReadonlySet<string> = new Set([TEAM_HARNESS, "nop", "oracle"]);

/** What a page shows for a default whose own log named no level (`DEFAULT_EFFORT_LABEL` in effective_effort.py). */
export const DEFAULT_EFFORT_LABEL = "default effort";

/** The effort to print for a run group: the API's label, else the request with the sentinel named plainly.
 *  A page stored before the label existed carries only the request, so the sentinel never reaches a reader. */
export function effortLabel(configuration: {
  readonly reasoningEffort: string | null;
  readonly effectiveReasoningEffort?: string | null;
}): string {
  if (configuration.effectiveReasoningEffort) return configuration.effectiveReasoningEffort;
  if (configuration.reasoningEffort === PROVIDER_DEFAULT) return DEFAULT_EFFORT_LABEL;
  return configuration.reasoningEffort ?? "";
}

/** A team seat's effort: a model seat the platform planned with no level leaves it to its CLI.
 *  A script has none, and a seat with no plan (an import) claims none. */
export function seatEffortLabel(plannedCli: string | null, reasoning: string | null | undefined): string {
  const unnamed = plannedCli && plannedCli !== "script" ? PROVIDER_DEFAULT : null;
  return effortLabel({ reasoningEffort: reasoning ?? unnamed });
}

/** Whether the label names a level the run was not asked for: a default that ran at one. */
export function levelNotRequested(configuration: {
  readonly reasoningEffort: string | null;
  readonly effectiveReasoningEffort?: string | null;
}): boolean {
  const label = effortLabel(configuration);
  return configuration.reasoningEffort === PROVIDER_DEFAULT && label !== DEFAULT_EFFORT_LABEL;
}
