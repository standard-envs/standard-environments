import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops every call, so the SQLite source runs without a logger. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const ctx = {userId: 'u', runKeys: ['audience:public'], runExtras: []};
/** Runs by number: 1 and 4 and 2 hold a reward, 3 and 5 hold none, and 4 and 2 tie on it. */
const RUNS: [number, number | null][] = [[1, 0.9], [2, 0.5], [3, null], [4, 0.5], [5, null]];

/** The run's id from its number, a lower-case UUID with hex letters so its upper-case form differs. */
const job = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** The task runs 1 and 2 belong to, the dataset run 3 is keyed to and the custom benchmark run 4 is keyed to, each as stored (lower case). */
const TASK = 'fedcba00-0000-4000-8000-000000000001', DATASET = 'fedcba00-0000-4000-8000-000000000002', BENCHMARK = 'fedcba00-0000-4000-8000-000000000003';

/** The task family runs 2 and 5 hold the stored key of, one a version of the family's task and one a fork returned to it. */
const FAMILY = {org: 'acme', name: 'widget'};

/** An in-memory replica of the two run tables under the schema's own names, holding RUNS and their keys, the *running* ones in flight. */
function replica(running: number[] = []): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  for (const [n, reward] of RUNS) {
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', NULL, ?, ?, 2, ?, ?, ?, 0, 0, 0, 0)`)
      .run(job(n), 1000 + n, running.includes(n) ? 'running' : 'succeeded', reward === null ? 0 : 1, reward, n <= 2 ? TASK : null);
    for (const key of ['audience:public', ...(n === 3 ? [`dataset:${DATASET}`] : []), ...(n === 4 ? [`cb:${BENCHMARK}`] : []), ...(n === 2 || n === 5 ? [`family:${FAMILY.org}/${FAMILY.name}`] : [])]) {
      db.prepare('INSERT INTO "runListKeys" VALUES (?, ?)').run(job(n), key);
    }
  }
  return new QueryDelegate(silent, db, schema);
}

/** The listed runs a `runs.list` query returns on the replica, as {id, cursor} pairs in order. */
async function listed(delegate: QueryDelegate, args: unknown, context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.list').fn({args: args as any, ctx: context as any}) as any) as any[];
  return rows.map(row => ({id: row.jobId as string, cursor: {jobId: row.jobId, submittedAt: row.submittedAt, statusRank: row.statusRank,
    hasReward: row.hasReward, bestReward: row.bestReward}}));
}

/** The runs `runs.byIds` returns on the replica for the ids asked, sorted so the order asserts nothing. */
async function byIds(delegate: QueryDelegate, jobIds: string[], context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.byIds').fn({args: {jobIds} as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string).sort();
}

/** The runs `runs.active` returns on the replica, in its order. */
async function active(delegate: QueryDelegate, context: object = ctx, args: object = {}) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.active').fn({args: args as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string);
}

/** Keys open runs 3 and 4, runs 1 and 5 are live shares, and runs 3 and 5 are withheld: one on each path, beside one shown on each. */
const opened = {userId: 'u', runKeys: [`dataset:${DATASET}`, `cb:${BENCHMARK}`], runExtras: [job(1), job(5)]};
const withheld = {...opened, runWithheld: [job(3), job(5)]};

test('a withheld run leaves runs.list whether a key or a live share opened it', async () => {
  const delegate = replica();
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [5, 4, 3, 1].map(job));
  assert.deepEqual((await listed(delegate, {}, withheld)).map(r => r.id), [4, 1].map(job));
});

test('a withheld run leaves runs.active whether a key or a live share opened it', async () => {
  const delegate = replica([1, 3, 4, 5]);
  assert.deepEqual(await active(delegate, opened), [5, 4, 3, 1].map(job));
  assert.deepEqual(await active(delegate, withheld), [4, 1].map(job));
});

test('a withheld run leaves runs.byIds whether a key or a live share opened it', async () => {
  const delegate = replica();
  const asked = [1, 3, 4, 5].map(job);
  assert.deepEqual(await byIds(delegate, asked, opened), asked);
  assert.deepEqual(await byIds(delegate, asked, withheld), [job(1), job(4)]);
});

test('runs.byIds returns exactly the visible runs it is asked for, not every visible run', async () => {
  const delegate = replica();
  assert.deepEqual(await byIds(delegate, [job(2), job(4)]), [job(2), job(4)]);
  assert.deepEqual(await byIds(delegate, [job(3)]), [job(3)]);
});

// REST parses a UUID in any case, so a valid upper-case one must find the runs the replica stores under its lower-case form.
test('a task, dataset or custom benchmark written in upper case scopes the list as its lower-case form does', async () => {
  const delegate = replica();
  for (const [scope, expected] of [[{taskId: TASK}, [2, 1]], [{datasetId: DATASET}, [3]], [{customBenchmarkId: BENCHMARK}, [4]]] as const) {
    const upper = Object.fromEntries(Object.entries(scope).map(([name, id]) => [name, id.toUpperCase()]));
    assert.deepEqual((await listed(delegate, {scope})).map(r => r.id), expected.map(job), `${JSON.stringify(scope)} as stored`);
    assert.deepEqual((await listed(delegate, {scope: upper})).map(r => r.id), expected.map(job), `${JSON.stringify(upper)} in upper case`);
  }
});

test('a task family scopes the list and the runs in flight to the runs holding its stored key, and no other', async () => {
  const delegate = replica([1, 2, 5]);
  const scope = {family: FAMILY};
  assert.deepEqual((await listed(delegate, {scope})).map(r => r.id), [5, 2].map(job));
  assert.deepEqual(await active(delegate, ctx, {scope}), [5, 2].map(job));
  assert.deepEqual((await listed(delegate, {scope: {family: {org: 'acme', name: 'other'}}})).map(r => r.id), []);
  assert.deepEqual((await listed(delegate, {scope: {family: {org: 'other', name: 'widget'}}})).map(r => r.id), []);
});

test('a task family narrows what the viewer may read and never widens it', async () => {
  const delegate = replica([2, 5]);
  const scope = {family: FAMILY};
  const closed = {userId: 'u', runKeys: [`dataset:${DATASET}`], runExtras: []};
  assert.deepEqual((await listed(delegate, {scope}, closed)).map(r => r.id), []);
  assert.deepEqual(await active(delegate, closed, {scope}), []);
  assert.deepEqual((await listed(delegate, {scope}, {...ctx, runWithheld: [job(5)]})).map(r => r.id), [job(2)]);
});

test('run ids written in upper case are asked for by runs.byIds as their lower-case form', async () => {
  assert.deepEqual(await byIds(replica(), [job(2), job(4)].map(id => id.toUpperCase())), [job(2), job(4)]);
});

test('a cursor whose job id is in upper case pages the same rows as the lower-case one', async () => {
  const delegate = replica();
  for (const order of ['desc', 'asc'] as const) {
    for (const {cursor} of await listed(delegate, {sort: 'reward', order})) {
      const lower = await listed(delegate, {sort: 'reward', order, start: cursor});
      const upper = await listed(delegate, {sort: 'reward', order, start: {...cursor, jobId: cursor.jobId.toUpperCase()}});
      assert.deepEqual(upper.map(r => r.id), lower.map(r => r.id), `${order} after ${cursor.jobId.toUpperCase()}`);
    }
  }
});

// Zero 1.11.3 reads a missing or null cursor field as null (query-builder.js, gatherStartConstraints), so a cursor on a run with no reward pages on.
test('paging by reward from every row, including the last with a reward and the first without, returns exactly the rows after it', async () => {
  const delegate = replica();
  const expected = {desc: [1, 4, 2, 5, 3], asc: [4, 2, 1, 5, 3]};
  for (const order of ['desc', 'asc'] as const) {
    const all = await listed(delegate, {sort: 'reward', order});
    assert.deepEqual(all.map(r => r.id), expected[order].map(job));
    for (const [i, {cursor}] of all.entries()) {
      const next = await listed(delegate, {sort: 'reward', order, start: cursor});
      assert.deepEqual(next.map(r => r.id), all.slice(i + 1).map(r => r.id), `${order} after ${cursor.jobId} (hasReward ${cursor.hasReward}, bestReward ${cursor.bestReward})`);
    }
  }
});
