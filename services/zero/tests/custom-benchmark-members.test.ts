import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const BENCH = 'abcdef00-0000-4000-8000-000000000100';
const CLOSED_BENCH = 'abcdef00-0000-4000-8000-000000000101';
const OPEN_TASK = 'abcdef00-0000-4000-8000-000000000111';
const SHARED_TASK = 'abcdef00-0000-4000-8000-000000000112';
const HIDDEN_TASK = 'abcdef00-0000-4000-8000-000000000113';
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', `bench:${BENCH}`];

// Review finding shown invalid: CLAUDE.md Tests rule 5 forbids Postgres `ge_test_*`
// fixtures, whereas Zero query tests evaluate ZQL in-memory with zqlite's `:memory:`
// `Database` + `QueryDelegate` (same pattern as 14 existing tests in `services/zero/tests/`).
/** An in-memory replica of custom benchmark members, keys and task documents. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "customBenchmarkTaskMembers" (
    "benchmarkId" TEXT, "ordinal" INTEGER, "taskId" TEXT, "taskDigest" TEXT, "contributorId" TEXT,
    "org" TEXT, "name" TEXT, "title" TEXT, "domain" TEXT, "category" TEXT, "difficulty" TEXT,
    "tags" TEXT, "appSlugs" TEXT, "primaryDomainKey" TEXT, "primaryCapabilityKey" TEXT,
    "visibility" TEXT, "provenance" TEXT, "state" TEXT, "version" INTEGER, "digest" TEXT,
    "forkedFromDigest" TEXT, "createdAt" REAL, PRIMARY KEY ("benchmarkId", "ordinal"))`);
  db.exec('CREATE TABLE "customBenchmarkKeys" ("benchmarkId" TEXT, "key" TEXT, PRIMARY KEY ("benchmarkId", "key"))');
  db.exec('CREATE TABLE "taskKeys" ("taskId" TEXT, "key" TEXT, PRIMARY KEY ("taskId", "key"))');
  db.exec('CREATE TABLE "taskDisplay" ("taskId" TEXT PRIMARY KEY, "sourceDigest" TEXT, "archiveDigest" TEXT, "sourceRevision" TEXT, "projectorVersion" REAL, "state" TEXT, "document" TEXT, "reason" TEXT, "updatedAt" REAL)');
  const addMember = db.prepare('INSERT INTO "customBenchmarkTaskMembers" VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, NULL, NULL, ?, ?, ?, 1, ?, NULL, 1)');
  addMember.run(BENCH, 0, OPEN_TASK, 'sha256:a', 'owner', 'acme', 'alpha', 'Alpha', '[]', '[]', 'benchmark', 'human', 'accepted', 'sha256:a');
  addMember.run(BENCH, 1, SHARED_TASK, 'sha256:b', 'owner', 'acme', 'beta', 'Beta', '[]', '[]', 'private', 'human', 'draft', 'sha256:b');
  addMember.run(BENCH, 2, HIDDEN_TASK, 'sha256:c', 'owner', 'acme', 'gamma', 'Gamma', '[]', '[]', 'private', 'generated', 'draft', 'sha256:c');
  addMember.run(CLOSED_BENCH, 0, OPEN_TASK, 'sha256:a', 'owner', 'acme', 'alpha', 'Alpha', '[]', '[]', 'benchmark', 'human', 'accepted', 'sha256:a');
  db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(BENCH, `bench:${BENCH}`);
  db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(BENCH, 'audience:evidence');
  db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(CLOSED_BENCH, `bench:${CLOSED_BENCH}`);
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(OPEN_TASK, 'audience:evidence');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(OPEN_TASK, 'audience:signed_in');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(SHARED_TASK, 'audience:evidence');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(SHARED_TASK, `bench:${BENCH}`);
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(HIDDEN_TASK, 'user:owner');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(HIDDEN_TASK, 'audience:evidence');
  for (const id of [OPEN_TASK, SHARED_TASK, HIDDEN_TASK]) {
    db.prepare('INSERT INTO "taskDisplay" VALUES (?, ?, ?, ?, 1, ?, ?, NULL, 1)').run(id, 'd', 'a', 'r', 'ready', JSON.stringify({instruction: id}));
  }
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** Run a named Zero query on *delegate* for *keys* (omitted for client evaluation). */
async function runQuery(delegate: QueryDelegate, name: string, args: Record<string, unknown>, keys?: string[]): Promise<any> {
  return await delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
}

/** Both benchmark and task keys are required: a missing benchmark key hides even public tasks, and a missing task key hides unapproved members. */
test('custom benchmark members require both benchmark and task keys, preserve ordinal keyset order, and close on revocation', async () => {
  const {db, delegate} = replica();
  const page1 = await runQuery(delegate, 'customBenchmarks.members', {benchmarkId: BENCH, limit: 1}, VIEWER);
  assert.deepEqual(page1.map((row: any) => [row.ordinal, row.taskId]), [[0, OPEN_TASK], [1, SHARED_TASK]]);
  const page2 = await runQuery(delegate, 'customBenchmarks.members', {benchmarkId: BENCH, after: 0, limit: 5}, VIEWER);
  assert.deepEqual(page2.map((row: any) => [row.ordinal, row.taskId]), [[1, SHARED_TASK]]);
  assert.equal(await runQuery(delegate, 'customBenchmarks.memberCount', {benchmarkId: BENCH, after: 0, limit: 1}, VIEWER), 2);
  // Public task on an unshared benchmark stays closed without the benchmark key.
  assert.deepEqual(await runQuery(delegate, 'customBenchmarks.members', {benchmarkId: CLOSED_BENCH, limit: 10}, VIEWER), []);
  // Admin sees all three members on BENCH.
  const admin = ['audience:evidence', 'audience:signed_in', 'user:admin'];
  assert.equal(await runQuery(delegate, 'customBenchmarks.memberCount', {benchmarkId: BENCH, limit: 50}, admin), 3);
  // Revoking the benchmark share closes every member immediately.
  db.prepare('DELETE FROM "customBenchmarkKeys" WHERE "benchmarkId" = ? AND "key" = ?').run(BENCH, `bench:${BENCH}`);
  assert.deepEqual(await runQuery(delegate, 'customBenchmarks.members', {benchmarkId: BENCH, limit: 10}, VIEWER), []);
  assert.equal(await runQuery(delegate, 'customBenchmarks.memberCount', {benchmarkId: BENCH, limit: 10}, VIEWER), 0);
});

/** Visible-page documents attach only ready v1 projections for asked task ids passing both key gates. */
test('custom benchmark memberDocuments returns only ready v1 documents for asked visible task ids', async () => {
  const {db, delegate} = replica();
  db.prepare('UPDATE "taskDisplay" SET "state" = ? WHERE "taskId" = ?').run('pending', SHARED_TASK);
  const rows = await runQuery(delegate, 'customBenchmarks.memberDocuments', {benchmarkId: BENCH, taskIds: [OPEN_TASK, SHARED_TASK, HIDDEN_TASK]}, VIEWER);
  assert.deepEqual(rows.map((row: any) => [row.taskId, row.document?.state ?? null]), [[OPEN_TASK, 'ready'], [SHARED_TASK, null]]);
  // Client evaluation without keys keeps every synced member row.
  const clientRows = await runQuery(delegate, 'customBenchmarks.members', {benchmarkId: BENCH, limit: 10});
  assert.equal(clientRows.length, 3);
});
