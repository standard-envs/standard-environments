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

/** One campaign, its key, its benchmark and two viewers' rows. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "campaigns" ("campaignId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "status" TEXT, "setup" TEXT, "configDigest" TEXT, "starterMayEnd" INTEGER, "harness" TEXT, "harnessVersion" TEXT, "provider" TEXT, "model" TEXT, "reasoningEffort" TEXT, "taskTotal" INTEGER, "finishedCount" INTEGER, "runningCount" INTEGER, "claimedCount" INTEGER, "contributorCount" INTEGER, "scoreSoFar" REAL, "publishError" TEXT, "createdAt" REAL, "firedAt" REAL, "completedAt" REAL, "endedAt" REAL, "publishedAt" REAL, "updatedAt" REAL)');
  db.exec('CREATE TABLE "campaignKeys" ("campaignId" TEXT, "key" TEXT, PRIMARY KEY ("campaignId", "key"))');
  db.exec('CREATE TABLE "campaignViewers" ("campaignId" TEXT, "userId" TEXT, "contributorRef" TEXT, "groupIds" TEXT, "isStarter" INTEGER, PRIMARY KEY ("campaignId", "userId"))');
  db.exec('CREATE TABLE "datasets" ("datasetId" TEXT PRIMARY KEY, "name" TEXT, "org" TEXT, "taskCount" INTEGER, "description" TEXT)');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" INTEGER, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec(`INSERT INTO "campaigns" VALUES
    ('11111111-1111-4111-8111-111111111111', 'd1', NULL, 'open', '{"harness":"codex"}', NULL, 1, 'codex', '1', 'openai', 'm', NULL, 10, 1, 2, 7, 1, 0.5, NULL, 100, 100, NULL, NULL, NULL, 100),
    ('22222222-2222-4222-8222-222222222222', 'd1', NULL, 'open', '{"harness":"codex"}', NULL, 0, 'codex', '1', 'openai', 'm', NULL, 10, 1, 2, 7, 1, 0.5, NULL, 200, 200, NULL, NULL, NULL, 200)`);
  db.exec(`INSERT INTO "campaignKeys" VALUES ('11111111-1111-4111-8111-111111111111', 'audience:signed_in'), ('22222222-2222-4222-8222-222222222222', 'user:bob')`);
  db.exec(`INSERT INTO "campaignViewers" VALUES
    ('11111111-1111-4111-8111-111111111111', 'alice', 'alice-ref', '[]', 1),
    ('11111111-1111-4111-8111-111111111111', 'bob', 'bob-ref', '[]', 0),
    ('22222222-2222-4222-8222-222222222222', 'bob', 'bob-ref', '[]', 1)`);
  db.exec(`INSERT INTO "datasets" VALUES ('d1', 'org/one', 'org', 10, NULL)`);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** One `campaigns.get` answer for a viewer holding *keys*. */
async function answer(delegate: QueryDelegate, campaignId: string, userId: string, keys: string[]): Promise<any> {
  return delegate.run(mustGetQuery(queries, 'campaigns.get').fn({args: {campaignId}, ctx: {userId, keys}} as any) as any) as any;
}

test('the board gets the keyed campaign, its benchmark and only this viewer’s row', /** One keyed detail read carries the viewer facts. */ async () => {
  const {delegate} = replica();
  const alice = await answer(delegate, '11111111-1111-4111-8111-111111111111', 'alice', ['audience:signed_in']);
  assert.equal(alice.dataset.name, 'org/one');
  assert.equal(alice.setup.harness, 'codex');
  assert.equal(alice.starterMayEnd, true);
  assert.deepEqual(alice.viewers.map(/** The viewer's row. */ (row: any) => row.userId), ['alice']);
  assert.equal(alice.viewers[0].isStarter, true);

  const bob = await answer(delegate, '11111111-1111-4111-8111-111111111111', 'bob', ['audience:signed_in']);
  assert.deepEqual(bob.viewers.map(/** The viewer's row. */ (row: any) => row.userId), ['bob']);
  assert.equal(bob.viewers[0].isStarter, false);
});

test('a campaign without the viewer’s key answers no row, and its viewer rows stay behind it', /** The key gates the campaign and the relation alike. */ async () => {
  const {delegate} = replica();
  assert.equal(await answer(delegate, "22222222-2222-4222-8222-222222222222", "alice", ["audience:signed_in"]), undefined);
  const bob = await answer(delegate, '22222222-2222-4222-8222-222222222222', 'bob', ['user:bob']);
  assert.deepEqual(bob.viewers.map(/** The viewer's row. */ (row: any) => row.userId), ['bob']);
});
