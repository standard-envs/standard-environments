import { describe, expect, it } from "vitest";

import { campaignStanding, type StandingTile } from "./campaign-standing";

/** Finished tiles for the first *count* tasks of a benchmark, each at *reward*. */
function finishedTiles(count: number, reward: number): StandingTile[] {
  return Array.from({ length: count }, (_unused, ordinal) => ({ ordinal, state: "finished", reward }));
}

/** A run group with *reward* on every one of the first *count* tasks. */
function run(digest: string, count: number, reward: number) {
  return {
    configDigest: digest,
    taskMeans: Object.fromEntries(Array.from({ length: count }, (_unused, ordinal) => [String(ordinal), reward])),
  };
}

describe("campaignStanding", () => {
  it("reads third of nine and a difference on 12 shared tasks for the tenth row (AE4)", () => {
    const above = [run("a", 240, 0.9), run("b", 57, 0.8)];
    const below = Array.from({ length: 6 }, (_unused, index) => run(`c${index}`, 57, 0.4 - index / 100));

    const standing = campaignStanding(finishedTiles(57, 0.5), [...above, ...below, run("tenth", 12, 0.25)]);

    expect(standing.finished).toBe(57);
    expect(standing.position).toBe(3);
    expect(standing.outOf).toBe(9);
    expect(standing.ladder.map((rung) => rung.run?.configDigest ?? "team").slice(0, 3)).toEqual(["a", "b", "team"]);
    expect(standing.short).toEqual([{ run: expect.objectContaining({ configDigest: "tenth" }), shared: 12, difference: 0.25 }]);
  });

  it("averages a run's means over the team's finished tasks only", () => {
    const later = { configDigest: "later", taskMeans: { "0": 1, "1": 0, "2": 0 } };

    const standing = campaignStanding(finishedTiles(2, 0.25), [later]);

    expect(standing.ladder).toEqual([
      { run: null, score: 0.25, position: 2 },
      { run: later, score: 0.5, position: 1 },
    ].reverse());
  });

  it("leaves out a run group with one shared task", () => {
    const standing = campaignStanding(finishedTiles(5, 0.5), [run("one", 1, 1)]);

    expect(standing.short).toEqual([]);
    expect(standing.ladder).toHaveLength(1);
  });

  it("shows the score with no position when nothing is comparable", () => {
    const standing = campaignStanding(finishedTiles(4, 0.5), []);

    expect(standing.score).toBe(0.5);
    expect(standing.position).toBeNull();
    expect(standing.ladder).toEqual([{ run: null, score: 0.5, position: 1 }]);
  });

  it("scores only finished tasks, as the mean of their rewards", () => {
    const tiles: StandingTile[] = [
      { ordinal: 0, state: "finished", reward: 1 },
      { ordinal: 1, state: "finished", reward: 0 },
      { ordinal: 2, state: "running", reward: null },
      { ordinal: 3, state: "open", reward: null },
    ];

    expect(campaignStanding(tiles, []).score).toBe(0.5);
    expect(campaignStanding(tiles, []).finished).toBe(2);
  });

  it("has no score before the first task finishes", () => {
    const standing = campaignStanding([{ ordinal: 0, state: "running", reward: null }], [run("a", 3, 1)]);

    expect(standing).toMatchObject({ finished: 0, score: null, position: null, ladder: [] });
  });

  it.each(["execution_integrity", "task_score"] as const)("keeps completion counts without scoring a population containing %s and integrity", (role) => {
    const tiles = [
      { ordinal: 0, state: "finished", reward: 0.5, machineResultRole: role },
      { ordinal: 1, state: "finished", reward: 1, machineResultRole: "execution_integrity" as const },
    ];

    expect(campaignStanding(tiles, [run("quality", 2, 1)])).toEqual({
      finished: 2, score: null, position: null, outOf: 0, ladder: [], short: [],
    });
  });

  it("preserves missing legacy rewards without inventing an integrity role", () => {
    const tiles = [
      { ordinal: 0, state: "finished", reward: 0.5 },
      { ordinal: 1, state: "finished", reward: null },
    ];

    expect(campaignStanding(tiles, [])).toMatchObject({ finished: 1, score: 0.5 });
  });

  it("does not rank or compare a mixed quality population on a numeric subset", () => {
    const mixed = { configDigest: "mixed", taskMeans: { "0": 1, "1": 1, "2": null } };
    const quality = run("quality", 3, 0.75);

    const standing = campaignStanding(finishedTiles(3, 0.5), [mixed, quality]);

    expect(standing.position).toBe(2);
    expect(standing.outOf).toBe(2);
    expect(standing.ladder.map((rung) => rung.run?.configDigest ?? "team")).toEqual(["quality", "team"]);
    expect(standing.short).toEqual([]);
  });

  it("gives a tied team the shared position, drawn first", () => {
    const standing = campaignStanding(finishedTiles(3, 0.5), [run("tied", 3, 0.5), run("top", 3, 0.75)]);

    expect(standing.position).toBe(2);
    expect(standing.ladder.map((rung) => [rung.run?.configDigest ?? "team", rung.position])).toEqual([
      ["top", 1],
      ["team", 2],
      ["tied", 2],
    ]);
  });
});
