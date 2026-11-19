// Unit tests for shared campaign board tile state transitions and score aggregation.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";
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
  finishProgress: /** Spread finishes across each 2-tile band in staggered order. */ (_tile, band, inBand, bandSize) =>
    ((inBand + band) % bandSize) / bandSize,
};

test(
  "boardTilesAt staggers intra-band pledges and finishes across multi-tile bands and preserves unrecorded rows",
  /** Verify open -> claimed -> running -> staggered finished transitions across 5 two-tile bands. */
  () => {
    const input = [
      makeTile(0, "finished", 0.8),
      makeTile(1, "finished", 0.6),
      makeTile(2, "finished", 0.4),
      makeTile(3, "finished", 0.2),
      makeTile(4, "claimed", null),
      makeTile(5, "finished", 1.0),
      makeTile(6, "finished", 0.5),
      makeTile(7, "finished", 0.0),
      makeTile(8, "finished", 0.9),
      makeTile(9, "finished", 0.7),
    ];

    const atZero = boardTilesAt(input, 10, 0, SCHEDULE);
    assert.ok(
      atZero.every(/** Check every tile starts open with cleared fields. */ (tile) =>
        tile.state === "open" && tile.contributorRef === null && tile.reward === null,
      ),
    );

    const midBandZero = boardTilesAt(input, 10, 12, SCHEDULE);
    assert.equal(midBandZero[0].state, "claimed", "inBand 0 pledges at frame 10");
    assert.equal(midBandZero[0].contributorRef, CONTRIBUTORS[0]);
    assert.equal(midBandZero[1].state, "open", "inBand 1 waits until frame 15");

    const midPledge = boardTilesAt(input, 10, 36, SCHEDULE);
    assert.equal(midPledge[2].state, "claimed");
    assert.equal(midPledge[2].contributorRef, CONTRIBUTORS[1]);
    assert.equal(midPledge[4].state, "open");

    const atFire = boardTilesAt(input, 10, 120, SCHEDULE);
    assert.ok(
      atFire.every(/** Check every tile enters running with null reward at fireAt. */ (tile) =>
        tile.state === "running" && tile.reward === null,
      ),
    );

    const midFinish = boardTilesAt(input, 10, 140, SCHEDULE);
    assert.equal(midFinish[0].state, "finished", "band 0 inBand 0 finishes at frame 130");
    assert.equal(midFinish[1].state, "running", "band 0 inBand 1 stays running until frame 155");
    assert.equal(midFinish[2].state, "running", "band 1 inBand 0 (progress 0.5) stays running until frame 155");
    assert.equal(midFinish[3].state, "finished", "band 1 inBand 1 (progress 0) finishes at frame 130");

    const atEnd = boardTilesAt(input, 10, 200, SCHEDULE);
    assert.equal(atEnd[0].state, "finished");
    assert.equal(atEnd[0].reward, 0.8);
    assert.equal(atEnd[0].trialId, "trial-0");
    assert.equal(atEnd[4].state, "running", "unrecorded fixture rows stay running after fireAt rather than inventing rewards");
    assert.equal(atEnd[4].reward, null);
  },
);

test(
  "boardTilesAt defaults to ordinal finish order when finishProgress is omitted",
  /** Verify HowItStarts fallback finishes earlier ordinals before later ones. */
  () => {
    const { finishProgress: _omit, ...ordinalSchedule } = SCHEDULE;
    const input = Array.from({ length: 10 }, /** Build finished tile at *i*. */ (_, i) => makeTile(i, "finished", 1));
    const midOrdinal = boardTilesAt(input, 10, 152, ordinalSchedule);
    assert.deepEqual(
      midOrdinal.map(/** Extract state per ordinal. */ (tile) => tile.state),
      ["finished", "finished", "finished", "finished", "finished", "running", "running", "running", "running", "running"],
    );
  },
);

test(
  "boardScore averages only finished tiles with non-null rewards and board-script exposes no duplicate re-exports",
  /** Verify null-safe mean reward and single-source module exports. */
  () => {
    const tiles = [
      makeTile(0, "finished", 1.0),
      makeTile(1, "finished", 0.5),
      makeTile(2, "finished", null),
      makeTile(3, "running", 0.9),
    ];
    assert.equal(boardScore(tiles), 0.75);
    assert.equal(boardScore([makeTile(0, "running", null), makeTile(1, "finished", null)]), null);

    const scriptAst = ts.createSourceFile(
      "board-script.ts",
      readFileSync(new URL("../src/board-script.ts", import.meta.url), "utf8"),
      ts.ScriptTarget.Latest,
    );
    const reexported = scriptAst.statements.flatMap(/** Collect named export specifiers from board-script.ts. */ (stmt) =>
      ts.isExportDeclaration(stmt) && stmt.exportClause && ts.isNamedExports(stmt.exportClause)
        ? stmt.exportClause.elements.map(/** Read exported identifier text. */ (el) => el.name.text)
        : [],
    );
    assert.equal(reexported.includes("boardTilesAt"), false, "boardTilesAt should be imported from board-state, not board-script");
    assert.equal(reexported.includes("CONTRIBUTORS"), false, "CONTRIBUTORS should be imported from board-state, not board-script");
  },
);
