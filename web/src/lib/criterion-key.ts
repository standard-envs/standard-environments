import type { Aggregation, Criterion, GradeEntry } from "@/contracts";

const STEP_TESTS = /^steps\/([^/]+)\/tests\//;

type Source = Pick<Criterion, "id" | "path">;

/** Return the short label used when the id is unique within its step. */
export function criterionKey(criterion: Source): string {
  const step = STEP_TESTS.exec(criterion.path)?.[1];
  return step ? `${step}/${criterion.id}` : criterion.id;
}

/** Find targets that a single key cannot address. */
export function repeatedKeys<T>(rows: readonly T[], key: (row: T) => string): Set<string> {
  const seen = new Set<string>();
  const repeated = new Set<string>();
  for (const row of rows) {
    const value = key(row);
    if (seen.has(value)) repeated.add(value);
    seen.add(value);
  }
  return repeated;
}

/** Qualify both sides of a comparison if either side repeats a step-local id. */
export function criterionRowKey(...sides: (readonly Source[])[]) {
  // Count repeats within each side so moving a unique step-local id between files
  // shows up as a change to its path.
  const repeated = new Set(sides.flatMap((rows) => [...repeatedKeys(rows, criterionKey)]));
  return (criterion: Source) => {
    const label = criterionKey(criterion);
    // Reserve the separator so a literal id cannot alias a path-qualified row.
    return repeated.has(label) || label.includes(" · ")
      ? `${criterion.path} · ${encodeURIComponent(criterion.id)}`
      : label;
  };
}

/** Bind a reported grade only when its dimension or its id identifies one row. */
export function criterionForGrade<C extends Pick<Criterion, "id" | "dimension">>(
  criteria: readonly C[],
  entry: Pick<GradeEntry, "criterionId" | "dimension">,
): C | undefined {
  const matches = criteria.filter((criterion) => criterion.id === entry.criterionId);
  if (matches.length <= 1) return matches[0];
  const exact = matches.filter((criterion) => criterion.dimension === entry.dimension);
  return exact.length === 1 ? exact[0] : undefined;
}

/** Name the native scoring policy consistently across task views. */
export function aggregationLabel(aggregation: Aggregation): string {
  return aggregation === "reported" ? "verifier-defined scoring" : aggregation;
}

/** Preserve declared editable weights when another rubric defines its own scoring. */
export function criterionShowsWeight(criterion: Pick<Criterion, "editable">, aggregation: Aggregation): boolean {
  return aggregation !== "reported" || criterion.editable === true;
}
