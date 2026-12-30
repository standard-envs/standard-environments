import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const DATASET = 'abcdef00-0000-4000-8000-000000000001';
const BENCHMARK = 'abcdef00-0000-4000-8000-000000000002';
const OTHER = 'abcdef00-0000-4000-8000-000000000003';
/** The viewer's own group, a group shared through the benchmark, a published one, a stranger's private one and one with no summary yet. */
const OWN = 'abcdef00-0000-4000-8000-000000000004';
const SHARED = 'abcdef00-0000-4000-8000-000000000005';
const PUBLISHED = 'abcdef00-0000-4000-8000-000000000006';
const CLOSED = 'abcdef00-0000-4000-8000-000000000007';
const MISSING = 'abcdef00-0000-4000-8000-000000000008';
const UNRELATED = 'abcdef00-0000-4000-8000-000000000009';
/** Each group's stored keys, as `run_group_keys.py` writes them: its submitter's, the operators' unless owner-only, and its benchmark's shares. */
const HELD: Record<string, string[]> = {
  [OWN]: ['user:viewer', 'audience:evidence'],
  [SHARED]: ['user:stranger', 'audience:evidence', `bench:${BENCHMARK}`],
  [PUBLISHED]: ['user:stranger', 'audience:evidence', `bench:${BENCHMARK}`, 'bench:open'],
  [CLOSED]: ['user:stranger'],
  [MISSING]: ['user:viewer', 'audience:evidence'],
  [UNRELATED]: ['user:viewer', 'audience:evidence', 'bench:open'],
};
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];
type Source = {datasetId: string} | {customBenchmarkId: string};

/** An in-memory replica of the group tables under the schema's own names: five groups of *source*, one of another, and their keys. */
function replica(source: Source): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "runGroups" ("groupId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT)');
  db.exec('CREATE TABLE "runGroupSummaries" ("groupId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "createdAt" REAL, "trialDataVisible" INTEGER, "summary" TEXT)');
  db.exec('CREATE TABLE "runGroupKeys" ("groupId" TEXT, "key" TEXT, PRIMARY KEY ("groupId", "key"))');
  db.exec('CREATE TABLE "runGroupActivity" ("groupId" TEXT PRIMARY KEY, "submittedBy" TEXT, "active" INTEGER)');
  db.exec('CREATE TABLE "runGroupReviewEvents" ("groupId" TEXT PRIMARY KEY, "revision" REAL)');
  const [dataset, benchmark] = 'datasetId' in source ? [DATASET, null] : [null, BENCHMARK];
  for (const [at, id] of [OWN, SHARED, PUBLISHED, CLOSED, MISSING].entries()) {
    db.prepare('INSERT INTO "runGroups" VALUES (?, ?, ?)').run(id, dataset, benchmark);
    db.prepare('INSERT INTO "runGroupReviewEvents" VALUES (?, 1)').run(id);
    if (id !== MISSING) db.prepare('INSERT INTO "runGroupSummaries" VALUES (?, ?, ?, ?, 1, ?)').run(id, dataset, benchmark, at, JSON.stringify({group: id}));
  }
  db.prepare('INSERT INTO "runGroups" VALUES (?, ?, NULL)').run(UNRELATED, OTHER);
  db.prepare('INSERT INTO "runGroupSummaries" VALUES (?, ?, NULL, 9, 1, ?)').run(UNRELATED, OTHER, '{}');
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "runGroupKeys" VALUES (?, ?)').run(id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The group ids *name* returns for a viewer holding *keys*, in the query's own order; no keys is a client's own evaluation. */
async function read(delegate: QueryDelegate, name: string, args: unknown, keys?: string[]): Promise<string[]> {
  const rows = await delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
  return (Array.isArray(rows) ? rows : rows ? [rows] : []).map((row: any) => row.groupId);
}

for (const source of [{datasetId: DATASET}, {customBenchmarkId: BENCHMARK}] as Source[]) {
  const label = Object.keys(source)[0];

  /** The stored keys are the whole grant: a group is listed when one of its keys is in the viewer's list, newest first. */
  test(`a ${label} list returns the groups holding one of the viewer's keys and no other`, async () => {
    const {delegate} = replica(source);
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, VIEWER), [PUBLISHED, OWN]);
    assert.deepEqual((await read(delegate, 'runGroups.idsForSource', source, VIEWER)).sort(), [OWN, PUBLISHED, MISSING].sort());
    const sharee = [...VIEWER, `bench:${BENCHMARK}`];
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, sharee), [PUBLISHED, SHARED, OWN]);
    const operator = ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator'];
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, operator), [PUBLISHED, SHARED, OWN]);
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, ['audience:public', 'user:nobody']), []);
    assert.deepEqual(await read(delegate, 'runGroups.idsForSource', source, ['audience:public', 'user:nobody']), []);
  });

  /** The id list names a group whose summary is not stored yet, which is how the browser knows its summary list is incomplete. */
  test(`a ${label} id list names a listed group before its summary is stored`, async () => {
    const {db, delegate} = replica(source);
    const ids = await read(delegate, 'runGroups.idsForSource', source, VIEWER);
    assert.ok(ids.includes(MISSING) && !(await read(delegate, 'runGroups.forSource', source, VIEWER)).includes(MISSING));
    const [dataset, benchmark] = 'datasetId' in source ? [DATASET, null] : [null, BENCHMARK];
    db.prepare('INSERT INTO "runGroupSummaries" VALUES (?, ?, ?, 7, 1, ?)').run(MISSING, dataset, benchmark, '{}');
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, VIEWER), [MISSING, PUBLISHED, OWN]);
  });

  /** A share the viewer holds opens another person's group in the plain list, and must not reach the own list. */
  test(`a ${label} own list returns only the groups the viewer submitted`, async () => {
    const {delegate} = replica(source);
    const sharee = [...VIEWER, `bench:${BENCHMARK}`, 'audience:evidence'];
    assert.deepEqual(await read(delegate, 'runGroups.ownForSource', source, sharee), [OWN]);
    assert.deepEqual(await read(delegate, 'runGroups.ownForSource', source, ['audience:public', 'bench:open']), []);
  });

  /** A key the pass removes takes the group out of the next evaluation, and a key it adds brings one in. */
  test(`a ${label} list follows a group's key rows as they change`, async () => {
    const {db, delegate} = replica(source);
    db.prepare('DELETE FROM "runGroupKeys" WHERE "groupId" = ? AND "key" = ?').run(PUBLISHED, 'bench:open');
    db.prepare('INSERT INTO "runGroupKeys" VALUES (?, ?)').run(CLOSED, 'bench:open');
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source, VIEWER), [CLOSED, OWN]);
    assert.deepEqual((await read(delegate, 'runGroups.idsForSource', source, VIEWER)).sort(), [OWN, CLOSED, MISSING].sort());
  });

  /** The replica stores lower-case ids, so a source written in upper case matches no row, never part of a list. */
  test(`a ${label} written in upper case lists nothing`, async () => {
    const {delegate} = replica(source);
    const upper = 'datasetId' in source ? {datasetId: DATASET.toUpperCase()} : {customBenchmarkId: BENCHMARK.toUpperCase()};
    assert.deepEqual(await read(delegate, 'runGroups.forSource', upper, VIEWER), []);
    assert.deepEqual(await read(delegate, 'runGroups.idsForSource', upper, VIEWER), []);
  });

  /** The client holds no keys, so its own evaluation must not drop a row the server already synced. */
  test(`a client evaluating a ${label} list without keys keeps every synced row of the source`, async () => {
    const {delegate} = replica(source);
    assert.deepEqual(await read(delegate, 'runGroups.forSource', source), [CLOSED, PUBLISHED, SHARED, OWN]);
    assert.deepEqual(await read(delegate, 'runGroups.ownForSource', source), [CLOSED, PUBLISHED, SHARED, OWN]);
    assert.equal((await read(delegate, 'runGroups.idsForSource', source)).length, 5);
  });
}

/** A group's review counter is read through the same keys as its row, so a viewer the group is closed to gets no event for it. */
test('a review counter is delivered for a group holding one of the viewer\'s keys and for no other', async () => {
  const {delegate} = replica({customBenchmarkId: BENCHMARK});
  assert.deepEqual(await read(delegate, 'runGroups.reviewEvents', {groupId: PUBLISHED}, VIEWER), [PUBLISHED]);
  assert.deepEqual(await read(delegate, 'runGroups.reviewEvents', {groupId: OWN}, VIEWER), [OWN]);
  assert.deepEqual(await read(delegate, 'runGroups.reviewEvents', {groupId: SHARED}, VIEWER), []);
  assert.deepEqual(await read(delegate, 'runGroups.reviewEvents', {groupId: CLOSED}, VIEWER), []);
  assert.deepEqual(await read(delegate, 'runGroups.reviewEvents', {groupId: CLOSED}), [CLOSED]);
});

/** Each listed group with its activity row, as the browser receives them; a group with none carries undefined. */
async function activity(delegate: QueryDelegate, keys?: string[]): Promise<Record<string, unknown>> {
  const rows = await delegate.run(mustGetQuery(queries, 'runGroups.activityForSource').fn({args: {customBenchmarkId: BENCHMARK}, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any) as any[];
  return Object.fromEntries(rows.map(row => [row.groupId, row.activity && [row.activity.submittedBy, row.activity.active]]));
}

/** Another person's name travels with the group alone: listed without its row, gone with the last key that opened it. */
test('an activity list names every open group, with its activity row when it has one', async () => {
  const {db, delegate} = replica({customBenchmarkId: BENCHMARK});
  const store = db.prepare('INSERT INTO "runGroupActivity" VALUES (?, ?, ?)');
  store.run(OWN, 'viewer', 1);
  store.run(PUBLISHED, 'stranger', null);
  store.run(CLOSED, 'stranger', 0);
  assert.deepEqual(await activity(delegate, VIEWER), {[OWN]: ['viewer', true], [PUBLISHED]: ['stranger', null], [MISSING]: undefined});
  db.prepare('DELETE FROM "runGroupKeys" WHERE "groupId" = ? AND "key" = ?').run(PUBLISHED, 'bench:open');
  assert.deepEqual(await activity(delegate, VIEWER), {[OWN]: ['viewer', true], [MISSING]: undefined});
  assert.deepEqual(await activity(delegate, ['audience:public', 'user:nobody']), {});
});
