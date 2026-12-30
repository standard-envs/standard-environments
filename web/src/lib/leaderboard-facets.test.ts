import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { buildTeamLabel, extractWorkflowFacets, filterCompetitors, groupCompetitors, type CompetitorRow } from "./leaderboard-facets";

const fixture = JSON.parse(readFileSync(
  "../services/api/tests/fixtures/team_leaderboard_facets.json", "utf8"));
const rows = fixture.rows;

describe("filterCompetitors", () => {
  for (const case_ of fixture.cases) {
    it(case_.name, () => {
      expect(filterCompetitors(fixture[case_.source ?? "rows"], case_.filters).map((row) => row.id)).toEqual(case_.ids);
    });
  }

  it("rejects a conjunction split across seats", () => {
    expect(filterCompetitors(rows, { seat_filters: [{ model: ["M1"], reasoning: ["low"] }] })).toEqual([]);
  });
});

describe("groupCompetitors", () => {
  for (const case_ of fixture.groups) {
    it(case_.name, () => {
      const source = case_.rows ?? fixture[case_.source ?? "rows"];
      const groups = groupCompetitors(source, case_.group_by, case_.step);
      expect(groups.map((g) => g.lineups)).toEqual(case_.buckets.map(([, ids]: [string, string[]]) => ids.length));
      expect(groups.map((group) => [group.key, group.rows.map((row) => row.id)])).toEqual(case_.buckets);
    });
  }

  it("tells colliding lineups apart by the seat that differs", () => {
    const shared = [{ name: "lead", role: "orchestrator", model: "Opus", cli: "claude" }];
    const first = [...shared, { name: "dev", role: "builder", model: "M1", cli: "codex" }];
    const second = [...shared, { name: "dev", role: "builder", model: "M1", cli: "cursor" }];
    expect(buildTeamLabel(first, [first, second])).toMatch(/\[dev codex M1\/builder\]$/);
    expect(buildTeamLabel(second, [first, second])).toMatch(/\[dev cursor M1\/builder\]$/);
  });

  it("counts a two-seat lineup once in its rung bucket", () => {
    const high = groupCompetitors(rows, "label:rung").find((group) => group.key === "HIGH");
    expect(high?.rows.map((row) => row.id)).toEqual(["team-a", "team-b", "team-a2"]);
    expect(high?.lineups).toBe(3);
  });

  it("groups multi-seat lineups by each stored seat name", () => {
    const lineups: CompetitorRow[] = [
      { id: "second", rank: 2, competitor_kind: "team", team: { seats: [{ name: "lead" }, { name: "reviewer" }] } },
      { id: "first", rank: 1, competitor_kind: "team", team: { seats: [{ name: "lead" }, { name: "builder" }] } },
    ];

    const groups = groupCompetitors(lineups, "seat");
    expect(groups.map((group) => [group.key, group.rows.map((row) => row.id)])).toEqual([
      ["builder", ["first"]], ["lead", ["first", "second"]], ["reviewer", ["second"]],
    ]);
  });
});

describe("extractWorkflowFacets", () => {
  it("matches the fixture", () => {
    expect(extractWorkflowFacets(rows)).toEqual(fixture.facets);
    const { labels } = extractWorkflowFacets(fixture.unicode);
    expect(Object.keys(labels)).toEqual(["rank", "Ａ", "😀"]);
    expect(labels.rank).toEqual(["Ａ", "😀"]);
  });
});
