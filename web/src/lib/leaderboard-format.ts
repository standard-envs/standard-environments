import type { RoundJudge } from "@/data/dataset-client";
import { effortLabel } from "./effort-label";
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

/** Agent options as "name=value" pairs in name order, or "default" when none are set. */
export function optionsText(options: Readonly<Record<string, unknown>>): string {
  return (
    Object.entries(options)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([name, value]) => `${name}=${JSON.stringify(value)}`)
      .join(", ") || "default"
  );
}
