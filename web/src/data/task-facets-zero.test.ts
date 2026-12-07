import { expect, it, vi } from "vitest";

import { fetchBenchmarkTaxonomyFacets } from "./dataset-client";
import { taskFacetsFromGroups } from "./task-facets-zero";

const DATASET = "58000000-0000-4000-8000-000000000008";

const GROUPS = [
  { count: 4, domain: "billing", category: "beta" },
  { count: 4, domain: "auth", category: "alpha" },
  { count: 9, domain: "ops", category: null },
  { count: 3, domain: null, category: "gamma" },
] as const;

it("counts nulls in the total, leaves them off the list, and breaks an equal count by value", () => {
  const domains = taskFacetsFromGroups("domain", GROUPS);
  expect(domains.total).toBe(20);
  expect(domains.items).toEqual([
    { value: "ops", taskCount: 9 },
    { value: "auth", taskCount: 4 },
    { value: "billing", taskCount: 4 },
  ]);
  expect(domains.derived).toBe(false);
  expect(domains.truncated).toBe(false);

  const categories = taskFacetsFromGroups("category", GROUPS);
  expect(categories.total).toBe(20);
  expect(categories.items).toEqual([
    { value: "alpha", taskCount: 4 },
    { value: "beta", taskCount: 4 },
    { value: "gamma", taskCount: 3 },
  ]);
});

it("orders equal mixed-case and accented labels the same way from Zero and from REST", async () => {
  const labels = ["éclat", "Apple", "zoo", "apple"];
  const fromZero = taskFacetsFromGroups("domain", labels.map((value) => ({ count: 2, domain: value, category: null }))).items.map((item) => item.value);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
    values: ["apple", "Apple", "éclat", "zoo"].map((value) => ({ value, count: 2 })),
    total: 8,
  }), { status: 200, headers: { "Content-Type": "application/json" } })));
  try {
    const fromRest = (await fetchBenchmarkTaxonomyFacets(DATASET, "domain")).items.map((item) => item.value);
    expect(fromZero).toEqual(["Apple", "apple", "zoo", "éclat"]);
    expect(fromRest).toEqual(fromZero);
  } finally {
    vi.unstubAllGlobals();
  }
});
