import { expect, it } from "vitest";
import fixture from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import { pageSchema, storedPageSchema } from "./custom-benchmark-leaderboard";
import { storedModelGroupPageSchema } from "./leaderboard-model-groups";

it("retains the enrichment flag on both stored page shapes", () => {
  const page = { ...fixture, items: [], incomplete: [], workflow_enriched: true };
  for (const schema of [storedPageSchema, storedModelGroupPageSchema]) {
    expect(schema.parse(page)).toHaveProperty("workflow_enriched", true);
  }
  expect(pageSchema.parse(page)).not.toHaveProperty("workflow_enriched");
});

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

it("requires a source and accepts reference-only model-group evidence", () => {
  const {evidence: _evidence, ...row} = fixture.items[0];
  void _evidence;
  const modelRow = {...row, model_group_id: "00000000-0000-4000-8000-000000000001", model_group_name: "Model A"};
  const page = {...fixture, items: [modelRow], incomplete: []};
  expect(storedModelGroupPageSchema.safeParse(page).success).toBe(false);
  const inline = {...page, items: [{...modelRow, evidence: fixture.items[0].evidence}]};
  expect(storedModelGroupPageSchema.parse(inline).items[0].evidence).toHaveLength(fixture.items[0].evidence.length);
  const split = {...page, items: [{...modelRow, evidence_count: 3, evidence_part: "part"}]};
  expect(storedModelGroupPageSchema.parse(split).items[0].evidence).toEqual([]);
});
