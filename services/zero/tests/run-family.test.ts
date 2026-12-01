import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops every call, so the SQLite source runs without a logger. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
/** The run's id from its number. */
const job = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
const FAMILY = 'family:acme/sort';

/** Runs by number as [family key, submitted at, purged, graded, keys]: 1 to 3 are the family's (3 purged), 4 is another family's,
 *  5 is the family's but opened only by `user:alice`, and 6 is the family's and still running. */
const RUNS: [string, number, boolean, boolean, string[]][] = [
  [FAMILY, 1001, false, true, ['audience:public']],
  [FAMILY, 1003, false, true, ['audience:public']],
  [FAMILY, 1002, true, true, ['audience:public']],
  ['family:acme/other', 1004, false, true, ['audience:public']],
  [FAMILY, 1005, false, true, ['user:alice']],
  [FAMILY, 1006, false, false, ['audience:public']],
];

/** An in-memory replica of the run tables under the schema's names, holding RUNS, an outcome part of run 1 for `user:alice` and
 *  one for `bench:b`, and a preference-only part that carries no outcomes. */
function replica(): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  db.exec(`CREATE TABLE "runListParts" ("jobId" TEXT, "part" TEXT, "key" TEXT, "hasPreference" INTEGER, "preference" TEXT,
    "hasOutcomes" INTEGER, "outcomes" TEXT, PRIMARY KEY ("jobId", "part", "key"))`);
  RUNS.forEach(([family, at, purged, graded, keys], index) => {
    const n = index + 1;
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', NULL, ?, 'succeeded', 2, 0, NULL, NULL, 0, ?, ?, 0)`).run(job(n), at, graded ? 1 : 0, purged ? 1 : 0);
    for (const key of [family, ...keys]) db.prepare('INSERT INTO "runListKeys" VALUES (?, ?)').run(job(n), key);
  });
  const part = db.prepare('INSERT INTO "runListParts" VALUES (?, ?, ?, ?, ?, ?, ?)');
  part.run(job(1), 'user_part', 'user:alice', 0, null, 1, JSON.stringify({t1: {grades: ['g1']}}));
  part.run(job(1), 'share_part', 'bench:b', 0, null, 1, JSON.stringify({t2: {grades: []}}));
  part.run(job(1), 'share_part', 'live:x', 1, JSON.stringify({human_preference: null}), 0, null);
  return new QueryDelegate(silent, db, schema);
}

/** `runs.byFamily` on the replica for *keys*. */
async function family(delegate: QueryDelegate, keys: string[], name = 'acme/sort') {
  return await delegate.run(mustGetQuery(queries, 'runs.byFamily').fn({args: {family: name} as any, ctx: {userId: 'u', keys} as any}) as any) as any[];
}

/** The public key reads every listed run of the family; a purged run is never listed. */
test('runs.byFamily returns the family\'s unpurged runs the viewer reads, newest first, in flight included', async () => {
  const rows = await family(replica(), ['audience:public']);
  assert.deepEqual(rows.map(row => row.jobId), [job(6), job(2), job(1)]);
});

/** A user key opens only the runs that name it, and another family's name returns none. */
test('runs.byFamily opens a run through any key the viewer holds, and no run of another family', async () => {
  const rows = await family(replica(), ['user:alice']);
  assert.deepEqual(rows.map(row => row.jobId), [job(5)]);
  assert.deepEqual(await family(replica(), ['audience:public'], 'acme/none'), []);
});

/** Run 1's outcome parts reach a viewer only through the keys that unlock them. */
test('runs.byFamily attaches only the outcome parts the viewer\'s keys unlock', async () => {
  const outcomes = /** Run 1's attached outcome bodies for a viewer holding *keys*. */ async (keys: string[]) =>
    (await family(replica(), keys)).find(row => row.jobId === job(1)).outcomeParts.map((part: any) => part.outcomes);
  assert.deepEqual(await outcomes(['audience:public']), []);
  assert.deepEqual(await outcomes(['audience:public', 'user:alice']), [{t1: {grades: ['g1']}}]);
  assert.deepEqual(await outcomes(['audience:public', 'live:x']), []);
});
