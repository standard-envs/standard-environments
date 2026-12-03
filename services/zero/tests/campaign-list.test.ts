import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});

/** The campaigns, their keys, the datasets and the custom benchmarks the list joins. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "campaigns" ("campaignId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "status" TEXT, "setup" TEXT, "configDigest" TEXT, "starterMayEnd" INTEGER, "harness" TEXT, "harnessVersion" TEXT, "provider" TEXT, "model" TEXT, "reasoningEffort" TEXT, "taskTotal" INTEGER, "finishedCount" INTEGER, "runningCount" INTEGER, "claimedCount" INTEGER, "contributorCount" INTEGER, "scoreSoFar" REAL, "publishError" TEXT, "createdAt" REAL, "firedAt" REAL, "completedAt" REAL, "endedAt" REAL, "publishedAt" REAL, "updatedAt" REAL)');
  db.exec('CREATE TABLE "campaignKeys" ("campaignId" TEXT, "key" TEXT, PRIMARY KEY ("campaignId", "key"))');
  db.exec('CREATE TABLE "datasets" ("datasetId" TEXT PRIMARY KEY, "name" TEXT, "org" TEXT, "taskCount" INTEGER, "description" TEXT)');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" INTEGER, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec(`INSERT INTO "campaigns" VALUES
    ('c1', 'd1', NULL, 'filling', '{"harness":"codex"}', NULL, 0, 'codex', '1', 'openai', 'm', NULL, 10, 0, 0, 10, 1, NULL, NULL, 100, NULL, NULL, NULL, NULL, 100),
    ('c2', NULL, 'b1', 'open', '{"harness":"codex"}', NULL, 0, 'codex', '1', 'openai', 'm', NULL, 10, 1, 2, 7, 1, 0.5, NULL, 200, 200, NULL, NULL, NULL, 200),
    ('c3', 'd2', NULL, 'open', '{"harness":"codex"}', NULL, 0, 'codex', '1', 'openai', 'm', NULL, 10, 1, 2, 7, 1, 0.5, NULL, 300, 300, NULL, NULL, NULL, 300),
    ('c4', 'd1', NULL, 'completed', '{"harness":"codex"}', NULL, 0, 'codex', '1', 'openai', 'm', NULL, 10, 10, 0, 0, 1, 0.9, NULL, 400, 400, 400, NULL, NULL, 400)`);
  db.exec(`INSERT INTO "campaignKeys" VALUES ('c1', 'audience:signed_in'), ('c2', 'audience:signed_in'), ('c3', 'user:bob'), ('c4', 'audience:signed_in')`);
  db.exec(`INSERT INTO "datasets" VALUES ('d1', 'public/one', 'public', 10, NULL), ('d2', 'secret/private', 'secret', 5, NULL), ('d3', 'unused/private', 'secret', 1, NULL)`);
  db.exec(`INSERT INTO "customBenchmarks" VALUES ('b1', 'alice', 'custom/one', '', 'public', 1, '[]', '[]', '[]', 'v1', '[]', 1, 1, NULL, NULL, 1, 1)`);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The answer to the campaign list for a viewer holding *keys*. */
async function answer(delegate: QueryDelegate, keys: string[]): Promise<any[]> {
  return (await delegate.run(mustGetQuery(queries, 'campaigns.list').fn({args: {}, ctx: {userId: 'viewer', keys}} as any) as any)) as any[];
}

test('the campaign list returns only the viewer’s keyed campaigns, newest first, with their benchmark names', /** One keyed page replaces REST ID discovery. */ async () => {
  const {delegate} = replica();
  const rows = await answer(delegate, ['audience:signed_in']);
  assert.deepEqual(rows.map(/** The campaign id. */ (row: any) => row.campaignId), ['c4', 'c2', 'c1']);
  assert.equal(rows[0].dataset.name, 'public/one');
  assert.equal(rows[0].dataset.org, 'public');
  assert.equal(rows[1].benchmark.name, 'custom/one');
  assert.equal(rows[1].dataset, undefined);
  assert.equal(JSON.stringify(rows).includes('secret/private'), false);
});

test('a dataset name reaches only a viewer whose campaign key opens it', /** The name travels with the campaign's key, never alone. */ async () => {
  const {delegate} = replica();
  const theirs = await answer(delegate, ['user:bob']);
  assert.deepEqual(theirs.map(/** The campaign id. */ (row: any) => row.campaignId), ['c3']);
  assert.equal(theirs[0].dataset.name, 'secret/private');
  assert.equal(JSON.stringify(await answer(delegate, ['audience:signed_in'])).includes('secret/private'), false);
});
