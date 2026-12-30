import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {publicSchema} from '../src/public-schema.ts';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {handleRequest} from './access.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});
const DATASET = 'abcdef00-0000-4000-8000-000000000041';
const ROUND = 'abcdef00-0000-4000-8000-000000000042';
const ANALYSIS = 'abcdef00-0000-4000-8000-000000000043';
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer'];
/** Rows as `_replace_rows` stores them, given out of order: equal scores and times leave the order to `tieRank`. */
const ROWS: [string, number, number, number, number, number, number, string | null, number[] | null][] = [
  // rowId, complete, score, completedAt, coveredTasks, roundNumber, tieRank, roundId, missingOrdinals
  ['row-low', 1, 0.5, 300, 4, 1, 0, null, null],
  ['row-tie-second', 1, 0.9, 200, 4, 1, 1, null, null],
  ['row-tie-first', 1, 0.9, 200, 4, 2, 0, ROUND, null],
  ['row-late', 1, 0.9, 250, 4, 1, 0, null, null],
  ['row-near', 0, 0.4, 100, 3, 2, 0, null, [2]],
  ['row-far', 0, 0.7, 400, 1, 1, 0, null, [1, 2, 3]],
  ['row-near-earlier', 0, 0.4, 100, 3, 1, 0, null, [0]],
  // REST pages no incomplete round without a public missing task (`_has_public_missing_task`).
  ['row-no-public-gap', 0, 0.9, 500, 4, 1, 0, null, null],
];

/** An in-memory replica of the round header, row, round and member tables under the schema's own names. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "storedDatasetRounds" ("datasetId" TEXT PRIMARY KEY, "published" INTEGER, "publicRows" INTEGER, "storedAt" REAL,'
    + ' "taskCount" INTEGER, "completeRoundCount" INTEGER, "scoresUpdating" INTEGER, "scoresStale" INTEGER, "taskModes" TEXT)');
  db.exec('CREATE TABLE "storedDatasetRoundRows" ("rowId" TEXT PRIMARY KEY, "datasetId" TEXT, "complete" INTEGER, "score" REAL,'
    + ' "completedAt" REAL, "coveredTasks" INTEGER, "roundNumber" INTEGER, "tieRank" INTEGER, "roundId" TEXT, "hasPublicGap" INTEGER, "missingOrdinals" TEXT, "publicRow" TEXT)');
  db.exec('CREATE TABLE "completedRounds" ("roundId" TEXT PRIMARY KEY, "latestAnalysisId" TEXT)');
  db.exec('CREATE TABLE "canonicalDatasetTaskMembers" ("datasetId" TEXT, "ordinal" INTEGER, "taskId" TEXT, "taskDigest" TEXT, "org" TEXT, "name" TEXT,'
    + ' "title" TEXT, "domain" TEXT, "category" TEXT, "difficulty" TEXT, "tags" TEXT, "appSlugs" TEXT, "primaryDomainKey" TEXT, "primaryCapabilityKey" TEXT,'
    + ' "visibility" TEXT, "provenance" TEXT, "state" TEXT, "version" INTEGER, "digest" TEXT, "forkedFromDigest" TEXT, "createdAt" REAL, "searchText" TEXT,'
    + ' "signedInRunCount" INTEGER, "signedInGradedTrialCount" INTEGER, "runReadiness" TEXT, PRIMARY KEY ("datasetId", "ordinal"))');
  db.exec('CREATE TABLE "taskKeys" ("taskId" TEXT, "key" TEXT, PRIMARY KEY ("taskId", "key"))');
  db.prepare('INSERT INTO "storedDatasetRounds" VALUES (?, 1, 1, 1000, 4, 4, 0, 0, ?)').run(DATASET, JSON.stringify(['team']));
  for (const [rowId, complete, score, completedAt, covered, number, tie, roundId, missing] of ROWS) {
    // `has_public_gap` is generated as `missing_ordinals IS NOT NULL`.
    db.prepare('INSERT INTO "storedDatasetRoundRows" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)').run(rowId, DATASET, complete, score,
      completedAt, covered, number, tie, roundId, missing === null ? 0 : 1, missing && JSON.stringify(missing), JSON.stringify({row: rowId}));
  }
  db.prepare('INSERT INTO "completedRounds" VALUES (?, NULL)').run(ROUND);
  for (const [ordinal, key] of [[0, 'audience:signed_in'], [1, 'audience:signed_in'], [2, 'user:author'], [3, 'audience:signed_in']] as const) {
    db.prepare('INSERT INTO "canonicalDatasetTaskMembers" VALUES (?, ?, ?, \'d\', \'org\', ?, \'t\', NULL, NULL, NULL, \'[]\', \'[]\', NULL, NULL,'
      + ' \'benchmark\', \'p\', \'accepted\', 1, \'d\', NULL, 0, \'\', 0, 0, NULL)').run(DATASET, ordinal, `task-${ordinal}`, `task-${ordinal}`);
    db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(`task-${ordinal}`, key);
  }
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

type Board = {taskModes: string[] | null; publicRows: boolean; scoresUpdating: boolean; scoresStale: boolean; completeRoundCount: number;
  completedRows: {rowId: string; publicRow: unknown; completedRound?: {latestAnalysisId: string | null}}[];
  incompleteRows: {rowId: string; missingOrdinals: number[] | null}[]};

/** The board `datasets.rounds` gives a signed-in viewer, or undefined when it gives none. */
async function board(delegate: QueryDelegate): Promise<Board | undefined> {
  const query = mustGetQuery(queries, 'datasets.rounds').fn({args: {datasetId: DATASET} as any, ctx: {userId: 'viewer', keys: VIEWER} as any});
  return await delegate.run(query as any) as unknown as Board | undefined;
}

test('a published header gives its rows in REST order, tie rank last, the incomplete ones REST pages, and a withdrawn one gives nothing', async () => {
  const {db, delegate} = replica();
  const shown = await board(delegate);
  assert.deepEqual(shown?.completedRows.map(/** Its id. */ row => row.rowId), ['row-late', 'row-tie-first', 'row-tie-second', 'row-low']);
  assert.deepEqual(shown?.incompleteRows.map(/** Its id. */ row => row.rowId), ['row-near-earlier', 'row-near', 'row-far']);
  assert.deepEqual(shown?.completedRows[0].publicRow, {row: 'row-late'});
  assert.deepEqual(shown?.incompleteRows[2].missingOrdinals, [1, 2, 3]);
  assert.deepEqual(shown?.taskModes, ['team']);
  db.prepare('UPDATE "storedDatasetRounds" SET "published" = 0 WHERE "datasetId" = ?').run(DATASET);
  assert.equal(await board(delegate), undefined);
  db.prepare('UPDATE "storedDatasetRounds" SET "published" = 1 WHERE "datasetId" = ?').run(DATASET);
  assert.equal((await board(delegate))?.completedRows.length, 4);
});

test('a header whose rows predate the stored public row gives nothing, so REST answers it', async () => {
  const {db, delegate} = replica();
  db.prepare('UPDATE "storedDatasetRounds" SET "publicRows" = 0 WHERE "datasetId" = ?').run(DATASET);
  assert.equal(await board(delegate), undefined);
});

test('score flags, the complete count and a round\'s latest analysis are read as stored now', async () => {
  const {db, delegate} = replica();
  db.prepare('UPDATE "storedDatasetRounds" SET "scoresUpdating" = 1, "scoresStale" = 1, "completeRoundCount" = 5 WHERE "datasetId" = ?').run(DATASET);
  db.prepare('UPDATE "completedRounds" SET "latestAnalysisId" = ? WHERE "roundId" = ?').run(ANALYSIS, ROUND);
  const shown = await board(delegate);
  assert.equal(shown?.scoresUpdating, true);
  assert.equal(shown?.scoresStale, true);
  assert.equal(shown?.completeRoundCount, 5);
  assert.equal(shown?.completedRows.find(/** The row with a registered round. */ row => row.rowId === 'row-tie-first')?.completedRound?.latestAnalysisId, ANALYSIS);
});

/** The members a viewer holding *keys* is given at *ordinals*, as ordinals. */
async function members(delegate: QueryDelegate, ordinals: number[], keys: string[]): Promise<number[]> {
  const query = mustGetQuery(queries, 'canonicalBenchmarks.membersByOrdinals').fn({args: {datasetId: DATASET, ordinals} as any, ctx: {userId: 'viewer', keys} as any});
  return ((await delegate.run(query as any)) as unknown as {ordinal: number}[]).map(/** Its ordinal. */ member => member.ordinal);
}

test('members by ordinal give only the ordinals asked for whose task the viewer holds a key to', async () => {
  const {delegate} = replica();
  assert.deepEqual(await members(delegate, [1, 2, 3], VIEWER), [1, 3]);
  assert.deepEqual(await members(delegate, [2], [...VIEWER, 'user:author']), [2]);
  assert.deepEqual(await members(delegate, [0], ['audience:public']), []);
});

test('a signed-out request for either query is refused, and the public schema still names one table', async () => {
  for (const [name, args] of [['datasets.rounds', {datasetId: DATASET}], ['canonicalBenchmarks.membersByOrdinals', {datasetId: DATASET, ordinals: [1]}]] as const) {
    const response = await handleRequest(new Request('http://localhost/query', {method: 'POST',
      body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])}));
    assert.equal(response.status, 401, name);
  }
  assert.deepEqual(Object.keys(publicSchema.tables), ['publicBenchmarkParts']);
});
