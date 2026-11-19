// Unit tests for shared campaign board tile state transitions and score aggregation.
// Test callbacks take no docstring: the test title says what each check verifies.
import assert from "node:assert/strict";
import { test } from "node:test";
import type { CampaignTask } from "../../web/src/data/campaigns-client.ts";
import { boardScore, boardTilesAt, CONTRIBUTORS, type BoardTimes } from "../src/board-state.ts";

/** Build one synthetic CampaignTask fixture row at *ordinal*. */
function makeTile(
  ordinal: number,
  state: CampaignTask["state"] = "finished",
  reward: number | null = 1,
): CampaignTask {
  return {
    campaignId: "camp-1",
    taskId: `task-${ordinal}`,
    ordinal,
    taskName: `bench-task-${ordinal}`,
    state,
    contributorRef: "orig-ref",
    contributorLabel: "Original",
    jobId: `job-${ordinal}`,
    trialId: state === "finished" ? `trial-${ordinal}` : null,
    reward,
    returnCount: 0,
    lastFailure: null,
    finishedAt: state === "finished" ? 1700000000000 : null,
    updatedAt: 1700000000000,
  };
}

const SCHEDULE: BoardTimes = {
  pledgeAt: /** Start pledging band *band* at 10 + band * 20. */ (band) => 10 + band * 20,
  pledgeFrames: 10,
  fireAt: 120,
  finishFrom: 130,
  finishFrames: 50,
  finishProgress: /** Spread finishes across each band in parallel. */ (_tile, band, inBand, bandSize) =>
    ((inBand + band) % bandSize) / bandSize,
};

test("boardTilesAt moves tiles from open to claimed by band, then running at fireAt, then finished with recorded fields", () => {
  const input = [
    makeTile(0, "finished", 0.8),
    makeTile(1, "finished", 0.4),
    makeTile(2, "claimed", null),
    makeTile(3, "finished", 1.0),
    makeTile(4, "finished", 0.0),
  ];

  const atZero = boardTilesAt(input, 5, 0, SCHEDULE);
  assert.ok(atZero.every((tile) => tile.state === "open" && tile.contributorRef === null && tile.reward === null));

  const midPledge = boardTilesAt(input, 5, 35, SCHEDULE);
  assert.equal(midPledge[0].state, "claimed");
  assert.equal(midPledge[0].contributorRef, CONTRIBUTORS[0]);
  assert.equal(midPledge[1].state, "claimed");
  assert.equal(midPledge[1].contributorRef, CONTRIBUTORS[1]);
  assert.equal(midPledge[2].state, "open");

  const atFire = boardTilesAt(input, 5, 120, SCHEDULE);
  assert.ok(atFire.every((tile) => tile.state === "running" && tile.reward === null));

  const atEnd = boardTilesAt(input, 5, 200, SCHEDULE);
  assert.equal(atEnd[0].state, "finished");
  assert.equal(atEnd[0].reward, 0.8);
  assert.equal(atEnd[0].trialId, "trial-0");
  assert.equal(atEnd[2].state, "running", "unrecorded fixture rows stay running after fireAt rather than inventing rewards");
  assert.equal(atEnd[2].reward, null);
});

test("boardScore averages only finished tiles with non-null rewards", () => {
  const tiles = [
    makeTile(0, "finished", 1.0),
    makeTile(1, "finished", 0.5),
    makeTile(2, "finished", null),
    makeTile(3, "running", 0.9),
  ];
  assert.equal(boardScore(tiles), 0.75);
  assert.equal(boardScore([makeTile(0, "running", null), makeTile(1, "finished", null)]), null);
});
