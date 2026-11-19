import { expect, it } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { pageSchema, storedPageSchema } from "./custom-benchmark-leaderboard";

it("accepts either inline evidence or a complete part reference, never a missing row", () => {
  const page = structuredClone(fixture);
  expect(storedPageSchema.safeParse(page).success).toBe(true);
  const {evidence: _evidence, ...row} = page.items[0];
  void _evidence;
  page.items[0] = row as typeof page.items[number];
  expect(storedPageSchema.safeParse(page).success).toBe(false);
  Object.assign(page.items[0], {evidence_count: 3, evidence_part: "part"});
  expect(storedPageSchema.safeParse(page).success).toBe(true);
  expect(pageSchema.safeParse(page).success).toBe(false);
});
