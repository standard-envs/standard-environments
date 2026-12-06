import type { DatasetLeaderboardContributor, RoundJudge } from "@/data/dataset-client";
import { PROVIDER_DEFAULT, effortLabel } from "./effort-label";
import { displayModelName } from "./self-hosted";

/** Frozen values as "name value" pairs; an argument list reads as it was typed. */
export function frozenValuesLabel(
  values: Readonly<Record<string, number | string | readonly string[]>>,
): string[] {
  return Object.entries(values).map(
    ([name, value]) => `${name} ${typeof value === "object" ? value.join(" ") : value}`,
  );
}

/** A round's frozen model values after its name, e.g. " · temperature 0.6 · cache_type_kv q8_0";
    they are what tells two rounds on one model apart. */
export function frozenSuffix(configuration: {
  readonly modelParameters?: Readonly<Record<string, number>> | null;
  readonly modelLoadSettings?: Readonly<Record<string, string | readonly string[]>> | null;
}): string {
  return [
    ...frozenValuesLabel(configuration.modelParameters ?? {}),
    ...frozenValuesLabel(configuration.modelLoadSettings ?? {}),
  ]
    .map((label) => ` · ${label}`)
    .join("");
}

/** Each judge of a round with the tasks it graded, most first. */
export function judgesText(judges: readonly RoundJudge[]): string {
  return judges
    .map((judge) => {
      const quantization = judge.modelQuantization ? ` · ${judge.modelQuantization}` : "";
      return `${displayModelName(judge.backend)}/${displayModelName(judge.model)}${quantization} · ${effortLabel({ reasoningEffort: judge.effort })} (${judge.trialCount})`;
    })
    .join(", ");
}

/** A table line: its text, and a task count shown beside it only where several share the round. */
export interface CountedLine {
  readonly text: string;
  readonly count: number | null;
}

/** One line per judge: its model, a harness backend dropped and a routed one kept, then any quantization or
 *  effort set; the tasks it graded count unless one judge graded all *taskCount* of them. */
export function judgeLines(judges: readonly RoundJudge[], taskCount: number): CountedLine[] {
  return judges.map(/** One judge's line and its count. */ (judge) => {
    const backend = displayModelName(judge.backend);
    const model = displayModelName(judge.model);
    const quantization = judge.modelQuantization ? ` · ${judge.modelQuantization}` : "";
    const effort = judge.effort && judge.effort !== PROVIDER_DEFAULT ? ` · ${effortLabel({ reasoningEffort: judge.effort })}` : "";
    return {
      text: `${backend.includes("/") ? `${backend}/${model}` : model}${quantization}${effort}`,
      count: judges.length > 1 || judge.trialCount !== taskCount ? judge.trialCount : null,
    };
  });
}

/** One line per contributor, largest share first as the API orders them; the task count shows unless one person covers all *taskCount*. */
export function contributorLines(contributors: readonly DatasetLeaderboardContributor[], taskCount: number): CountedLine[] {
  return contributors.map(/** One contributor's line and its count. */ (share) => ({
    text: share.name,
    count: contributors.length > 1 || share.taskCount !== taskCount ? share.taskCount : null,
  }));
}

/** The attempts figure, with the attempts beyond one per task as "(+n)" and spelled out in its hover text. */
export function attemptsCell(attemptCount: number, taskCount: number): { text: string; title?: string } {
  const extra = attemptCount - taskCount;
  return extra > 0
    ? { text: `${attemptCount} (+${extra})`, title: `${extra} extra attempts` }
    : { text: `${attemptCount}` };
}

/** Agent options as "name=value" pairs without a `reasoning_effort` the Reasoning cell already reads the same, or "—" when none remain. */
export function optionsCell(
  options: Readonly<Record<string, unknown>>,
  configuration: { readonly reasoningEffort: string | null; readonly effectiveReasoningEffort?: string | null },
): string {
  const shown = effortLabel(configuration);
  const kept = Object.fromEntries(
    Object.entries(options).filter(
      /** Keep every option but a requested effort whose label is the one the Reasoning cell shows. */
      ([name, value]) => !(name === "reasoning_effort" && typeof value === "string" && effortLabel({ reasoningEffort: value }) === shown),
    ),
  );
  return Object.keys(kept).length ? optionsText(kept) : "—";
}

/** Agent options as "name=value" pairs in name order, or "default" when none are set. */
export function optionsText(options: Readonly<Record<string, unknown>>): string {
  return (
    Object.entries(options)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([name, value]) => `${name}=${JSON.stringify(value)}`)
      .join(", ") || "default"
  );
}
