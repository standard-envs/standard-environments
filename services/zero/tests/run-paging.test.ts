import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops every call, so the SQLite source runs without a logger. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const ctx = {userId: 'u'};
/** Runs by number: 1 and 4 and 2 hold a reward, 3 and 5 hold none, and 4 and 2 tie on it. */
const RUNS: [number, number | null][] = [[1, 0.9], [2, 0.5], [3, null], [4, 0.5], [5, null]];

/** The run's id from its number, a lower-case UUID with hex letters so its upper-case form differs. */
const job = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** The task runs 1 and 2 belong to, the dataset run 3 is keyed to and the custom benchmark run 4 is keyed to, each as stored (lower case). */
const TASK = 'fedcba00-0000-4000-8000-000000000001', DATASET = 'fedcba00-0000-4000-8000-000000000002', BENCHMARK = 'fedcba00-0000-4000-8000-000000000003';

/** An in-memory replica of the two run tables under the schema's own names, holding RUNS and their keys, the *running* ones in flight, each row computed at *computed* (else 0). */
function replica(running: number[] = [], computed: Record<number, number> = {}, db = new Database(silent, ':memory:')): QueryDelegate {
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  // PR 15: viewers hold the same key rows `store_viewer_keys` writes.
  db.exec('CREATE TABLE "viewerKeys" ("viewer" TEXT, "key" TEXT, PRIMARY KEY ("viewer", "key"))');
  db.prepare('INSERT INTO "viewerKeys" VALUES (?, ?)').run('u', 'audience:public');
  db.prepare('INSERT INTO "viewerKeys" VALUES (?, ?)').run('u', `cb:${BENCHMARK}`);
  for (const [n, reward] of RUNS) {
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', NULL, ?, ?, 2, ?, ?, ?, 0, 0, 0, ?)`)
      .run(job(n), 1000 + n, running.includes(n) ? 'running' : 'succeeded', reward === null ? 0 : 1, reward, n <= 2 ? TASK : null, computed[n] ?? 0);
    for (const key of ['audience:public', ...(n === 1 || n === 5 ? [`live:${job(n)}`] : []), ...(n === 3 ? [`dataset:${DATASET}`] : []), ...(n === 4 ? [`bench:${BENCHMARK}`, `cb:${BENCHMARK}`] : [])]) {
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
async function active(delegate: QueryDelegate, context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.active').fn({args: {} as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string);
}

/** Account `w` holds dataset, benchmark and live-share keys as rows. */
const opened = {userId: 'w'};

/** A replica where `w` holds its two keys as rows, *running* in flight, and the database to hold or give back runs on. */
function heldReplica(running: number[] = []): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  const delegate = replica(running, {}, db);
  for (const key of [`dataset:${DATASET}`, `bench:${BENCHMARK}`, `cb:${BENCHMARK}`, `live:${job(1)}`, `live:${job(5)}`]) {
    db.prepare('INSERT INTO "viewerKeys" VALUES (?, ?)').run('w', key);
  }
  return {db, delegate};
}

/** What a hold's commit does to the replica: run *n* keeps its row and loses every key. */
const hold = (db: Database, n: number) => db.prepare('DELETE FROM "runListKeys" WHERE "jobId" = ?').run(job(n));

/** PR 15: a hold deletes the run's keys, so the row a trailing replica still holds is served by no runs query until the pass. */
test('a held run leaves every runs query while its row is still in the replica, and the pass gives it back', async () => {
  const {db, delegate} = heldReplica([1, 3, 4, 5]);
  const asked = [1, 3, 4, 5].map(job);
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [5, 4, 3, 1].map(job));
  hold(db, 3);
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [5, 4, 1].map(job));
  assert.deepEqual(await active(delegate, opened), [5, 4, 1].map(job));
  assert.deepEqual(await byIds(delegate, asked, opened), [1, 4, 5].map(job));
  db.prepare('INSERT INTO "runListKeys" VALUES (?, ?)').run(job(3), `dataset:${DATASET}`);
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [5, 4, 3, 1].map(job));
});

/** Spec 15 item 4: deleting a `live:` key removes its run from every runs query. */
test('a held run leaves every runs query when only a live share opened it', async () => {
  const {db, delegate} = heldReplica([1, 3, 4, 5]);
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [5, 4, 3, 1].map(job));
  hold(db, 5);
  assert.deepEqual((await listed(delegate, {}, opened)).map(r => r.id), [4, 3, 1].map(job));
  assert.deepEqual(await active(delegate, opened), [4, 3, 1].map(job));
  assert.deepEqual(await byIds(delegate, [5].map(job), opened), []);
});

/** PR 15: an account holding no `viewerKeys` row, whatever the context carries, is served no run. */
test('an account with no viewer key rows gets no run from any runs query', async () => {
  const delegate = replica([1, 2, 3, 4, 5]);
  const stranger = {userId: 'v', runKeys: ['audience:public'], runExtras: [job(1)]};
  assert.deepEqual(await listed(delegate, {}, stranger), []);
  assert.deepEqual(await active(delegate, stranger), []);
  assert.deepEqual(await byIds(delegate, [1, 2, 3, 4, 5].map(job), stranger), []);
});

/** A custom benchmark scope needs the viewer's matching `cb:` row, even for public runs. */
test('a custom benchmark scope requires its viewer key row', async () => {
  const {db, delegate} = heldReplica();
  const scope = {scope: {customBenchmarkId: BENCHMARK}};
  assert.deepEqual((await listed(delegate, scope)).map(r => r.id), [4].map(job));
  db.prepare('DELETE FROM "viewerKeys" WHERE "viewer" = ? AND "key" = ?').run('u', `cb:${BENCHMARK}`);
  assert.deepEqual(await listed(delegate, scope), []);
});

/** A `cb:` filter grant alone never opens runs outside a viewer's audience keys. */
test('a custom benchmark key does not itself open a run', async () => {
  const {db, delegate} = heldReplica();
  db.prepare('DELETE FROM "viewerKeys" WHERE "viewer" = ? AND "key" = ?').run('u', 'audience:public');
  assert.deepEqual(await listed(delegate, {}), []);
  assert.deepEqual(await listed(delegate, {scope: {customBenchmarkId: BENCHMARK}}), []);
});

/** PR 15: a revoke is the deleted row; the same context then reads no run. */
test('deleting the viewer key row drops every run it opened, with the context unchanged', async () => {
  const db = new Database(silent, ':memory:');
  const delegate = replica([], {}, db);
  assert.equal((await listed(delegate, {})).length > 0, true);
  db.prepare('DELETE FROM "viewerKeys" WHERE "viewer" = ?').run('u');
  assert.deepEqual(await listed(delegate, {}), []);
});


/** The ids narrow the visible set, so a search page syncs only its own rows. */
test('runs.byIds returns exactly the visible runs it is asked for, not every visible run', async () => {
  const delegate = replica();
  assert.deepEqual(await byIds(delegate, [job(2), job(4)]), [job(2), job(4)]);
  assert.deepEqual(await byIds(delegate, [job(3)]), [job(3)]);
});

/** REST parses a UUID in any case, so an upper-case one must find the runs stored under its lower-case form. */
test('a task, dataset or custom benchmark written in upper case scopes the list as its lower-case form does', async () => {
  const delegate = replica();
  for (const [scope, expected] of [[{taskId: TASK}, [2, 1]], [{datasetId: DATASET}, [3]], [{customBenchmarkId: BENCHMARK}, [4]]] as const) {
    const upper = Object.fromEntries(Object.entries(scope).map(([name, id]) => [name, id.toUpperCase()]));
    assert.deepEqual((await listed(delegate, {scope})).map(r => r.id), expected.map(job), `${JSON.stringify(scope)} as stored`);
    assert.deepEqual((await listed(delegate, {scope: upper})).map(r => r.id), expected.map(job), `${JSON.stringify(upper)} in upper case`);
  }
});

/** The same case rule for ids a caller names, as REST accepts them. */
test('run ids written in upper case are asked for by runs.byIds as their lower-case form', async () => {
  assert.deepEqual(await byIds(replica(), [job(2), job(4)].map(id => id.toUpperCase())), [job(2), job(4)]);
});

/** The same case rule for a cursor's job id, its final tiebreak. */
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

/** Zero 1.11.5 reads a missing or null cursor field as null (`gatherStartConstraints`), so a no-reward cursor pages on. */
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
