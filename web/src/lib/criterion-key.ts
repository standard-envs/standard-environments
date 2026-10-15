import type { Aggregation, Criterion, GradeEntry } from "@/contracts";

const STEP_TESTS = /^steps\/([^/]+)\/tests\//;

/** A criterion's identity: ids are unique per step, so a step criterion's key joins
 * its step folder; a single-step criterion keeps its bare id. */
export function criterionKey(criterion: Pick<Criterion, "id" | "path">): string {
  const step = STEP_TESTS.exec(criterion.path)?.[1];
  return step ? `${step}/${criterion.id}` : criterion.id;
}

/** The projected criterion a grade row scores: its own dimension's when two steps
 * share the id, otherwise the one criterion with that id. */
export function criterionForGrade<C extends Pick<Criterion, "id" | "dimension">>(
  criteria: readonly C[],
  entry: Pick<GradeEntry, "criterionId" | "dimension">,
): C | undefined {
  const matches = criteria.filter((criterion) => criterion.id === entry.criterionId);
  return matches.find((criterion) => criterion.dimension === entry.dimension) ?? matches[0];
}

/** Name the native scoring policy consistently across task views. */
export function aggregationLabel(aggregation: Aggregation): string {
  return aggregation === "reported" ? "verifier-defined scoring" : aggregation;
}

/** Preserve declared editable weights when another rubric defines its own scoring. */
export function criterionShowsWeight(criterion: Pick<Criterion, "editable">, aggregation: Aggregation): boolean {
  return aggregation !== "reported" || criterion.editable === true;
}
