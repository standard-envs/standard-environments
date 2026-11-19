// Unit tests for shared campaign board tile state transitions, crossfade timing, and single-source exports.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import ts from "typescript";
import type { CampaignTask } from "../../web/src/data/campaigns-client.ts";
import { campaignStanding } from "../../web/src/lib/campaign-standing.ts";
import { boardTilesAt, CONTRIBUTORS, loopCrossfadeOpacity, type BoardTimes } from "../src/board-state.ts";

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

/** Collect every exported symbol or wildcard from *ast* across all declaration kinds. */
function collectExportedNames(ast: ts.SourceFile): string[] {
  const names: string[] = [];
  for (const stmt of ast.statements) {
    if (ts.isExportDeclaration(stmt)) {
      if (!stmt.exportClause) names.push("*");
      else if (ts.isNamedExports(stmt.exportClause)) {
        for (const el of stmt.exportClause.elements) names.push(el.name.text);
      } else names.push(stmt.exportClause.name.text);
      continue;
    }
    const isExported =
      ts.canHaveModifiers(stmt) &&
      (ts.getModifiers(stmt)?.some(/** Match export keyword modifier. */ (m) => m.kind === ts.SyntaxKind.ExportKeyword) ?? false);
    if (!isExported) continue;
    if (ts.isVariableStatement(stmt)) {
      for (const decl of stmt.declarationList.declarations) {
        if (ts.isIdentifier(decl.name)) names.push(decl.name.text);
      }
    } else if (
      (ts.isFunctionDeclaration(stmt) ||
        ts.isClassDeclaration(stmt) ||
        ts.isInterfaceDeclaration(stmt) ||
        ts.isTypeAliasDeclaration(stmt) ||
        ts.isEnumDeclaration(stmt)) &&
      stmt.name
    ) {
      names.push(stmt.name.text);
    }
  }
  return names.sort();
}

/** Collect all import module specifiers and JSX spread target identifiers from *relPath*. */
function inspectSourceAst(relPath: string): {
  readonly imports: string[];
  readonly calls: string[];
  readonly spreads: string[];
} {
  const ast = ts.createSourceFile(
    relPath,
    readFileSync(new URL(relPath, import.meta.url), "utf8"),
    ts.ScriptTarget.Latest,
    true,
    relPath.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS,
  );
  const imports: string[] = [];
  const calls: string[] = [];
  const spreads: string[] = [];
  /** Visit every AST node in *node* without matching comments or string literals. */
  const visit = (node: ts.Node): void => {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      imports.push(node.moduleSpecifier.text);
    } else if (ts.isCallExpression(node)) {
      calls.push(node.expression.getText(ast));
    } else if (ts.isSpreadAssignment(node)) {
      spreads.push(node.expression.getText(ast));
    }
    ts.forEachChild(node, visit);
  };
  visit(ast);
  return { imports, calls, spreads };
}

test(
  "compositions share web campaignStanding, seamless last-frame crossfade, single-source exports, and test typechecking",
  /** Verify campaignStanding count/score parity, crossfade ramp, AST wiring, and standalone @types/node. */
  () => {
    const tiles = [
      makeTile(0, "finished", 1.0),
      makeTile(1, "finished", 0.5),
      makeTile(2, "finished", null),
      makeTile(3, "running", 0.9),
    ];
    const standing = campaignStanding(tiles, []);
    assert.equal(standing.finished, 2, "campaignStanding finished count excludes null-reward rows so score and count agree");
    assert.equal(standing.score, 0.75);
    assert.equal(campaignStanding([makeTile(0, "running", null), makeTile(1, "finished", null)], []).score, null);

    const rawFixture = JSON.parse(readFileSync(new URL("../fixtures/randombench-convert-filling.raw.json", import.meta.url), "utf8"));
    const finishedItems = rawFixture.tasks.items.filter(
      /** Keep recorded fixture items whose wire state is finished. */ (item: { state: string }) => item.state === "finished",
    );
    assert.ok(finishedItems.length > 0);
    assert.ok(
      finishedItems.every(/** Verify every finished fixture item carries a numeric reward. */ (item: { reward: unknown }) => typeof item.reward === "number"),
    );

    assert.equal(loopCrossfadeOpacity(222, 240), 0, "crossfade stays 0 at durationInFrames - 18");
    assert.equal(loopCrossfadeOpacity(230, 240), 8 / 17, "interior frame 230 interpolates linearly to 8/17");
    assert.equal(loopCrossfadeOpacity(239, 240), 1, "last rendered frame 239 reaches full 1.0 opacity for a seamless wrap");

    const scriptAst = ts.createSourceFile(
      "board-script.ts",
      readFileSync(new URL("../src/board-script.ts", import.meta.url), "utf8"),
      ts.ScriptTarget.Latest,
    );
    assert.deepEqual(
      collectExportedNames(scriptAst),
      ["BoardTimes", "boardAt"],
      "board-script.ts should export only boardAt and BoardTimes (no duplicate boardScore, boardTilesAt, or CONTRIBUTORS)",
    );

    const fixtureInfo = inspectSourceAst("../src/fixture.ts");
    assert.ok(fixtureInfo.calls.includes("campaignFromWire") && fixtureInfo.calls.includes("campaignWireSchema.parse"));

    const loopsInfo = inspectSourceAst("../src/compositions/landing-loops.tsx");
    assert.equal(loopsInfo.imports.some(/** Match direct raw JSON imports. */ (s) => s.includes("fixtures/")), false);
    assert.ok(loopsInfo.calls.includes("campaignStanding") && loopsInfo.calls.includes("loopCrossfadeOpacity"));

    const howInfo = inspectSourceAst("../src/compositions/how-it-starts.tsx");
    assert.ok(howInfo.calls.includes("campaignStanding"));

    const setupBandInfo = inspectSourceAst("../src/parts/setup-band.tsx");
    assert.equal(setupBandInfo.imports.some(/** Match direct raw JSON imports. */ (s) => s.includes("fixtures/")), false);
    assert.equal(
      setupBandInfo.spreads.includes("recordedCampaign"),
      false,
      "SetupBand must pick only benchmark/dataset target fields rather than spreading all of recordedCampaign",
    );

    const motionPkg = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
    const webPkg = JSON.parse(readFileSync(new URL("../../web/package.json", import.meta.url), "utf8"));
    assert.equal(
      motionPkg.devDependencies?.["@types/node"],
      webPkg.devDependencies?.["@types/node"],
      "motion/package.json must declare @types/node at web's exact pin",
    );

    const tsconfigText = readFileSync(new URL("../tsconfig.json", import.meta.url), "utf8");
    const { config } = ts.parseConfigFileTextToJson("tsconfig.json", tsconfigText);
    assert.ok(config?.include?.includes("tests"), "motion/tsconfig.json include must cover tests/");
    assert.equal(
      config?.compilerOptions?.typeRoots?.includes("../web/node_modules/@types") ?? false,
      false,
      "motion/tsconfig.json should resolve @types/node from motion's own devDependencies",
    );
  },
);
