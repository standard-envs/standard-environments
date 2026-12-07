import type { TaxonomyFacets, TaxonomyField } from "./dataset-client";

/** One grouped count from `canonicalBenchmarks.taskFacets`. */
export type TaskFacetGroup = {
  readonly count: number;
  readonly domain?: string | null;
  readonly category?: string | null;
};

/** Higher count first, then the value by code point, as `GET /tasks/facets` orders its rows. */
function compareFacetCounts(left: { value: string; taskCount: number }, right: { value: string; taskCount: number }): number {
  const byCount = right.taskCount - left.taskCount;
  if (byCount !== 0) return byCount;
  // Deterministic code-point tie-break; mixed-case or non-ASCII values can differ from Postgres locale collation.
  if (left.value < right.value) return -1;
  if (left.value > right.value) return 1;
  return 0;
}

/** REST's facet list from Zero's groups: a null value adds to the total and stays off the list. */
export function taskFacetsFromGroups(field: TaxonomyField, groups: readonly TaskFacetGroup[]): TaxonomyFacets {
  const items: { value: string; taskCount: number }[] = [];
  let total = 0;
  for (const group of groups) {
    total += group.count;
    const value = group[field];
    if (typeof value === "string") items.push({ value, taskCount: group.count });
  }
  items.sort(compareFacetCounts);
  return { items, total, derived: false, truncated: false };
}
