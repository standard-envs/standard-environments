import { expect, it } from "vitest";

import { taskFacetsFromGroups } from "./task-facets-zero";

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
