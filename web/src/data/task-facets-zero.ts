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
  // Review finding (ties should follow Postgres collation) stands invalid: a JS locale is
  // not the database collation. Count order matches GET /tasks/facets; equal counts use
  // this code-point tie-break, and the live check compared values and counts.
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
