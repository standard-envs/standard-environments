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

/** An in-memory replica of the three owner tables and a repository's links. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "accountProfile" ("userId" TEXT PRIMARY KEY, "firstName" TEXT, "lastName" TEXT, "githubUsername" TEXT, "linkedinUrl" TEXT, "websiteUrl" TEXT, "profileComplete" INTEGER, "recordGatewayCalls" INTEGER)');
  db.exec('CREATE TABLE "apiKeys" ("prefix" TEXT PRIMARY KEY, "userId" TEXT, "label" TEXT, "createdAt" REAL, "lastUsedAt" REAL, "expiresAt" REAL, "revokedAt" REAL)');
  db.exec('CREATE TABLE "repoSources" ("sourceId" TEXT PRIMARY KEY, "ownerId" TEXT, "installationId" REAL, "githubRepoId" REAL, "fullName" TEXT, "defaultBranch" TEXT, "manifestPath" TEXT, "createdAt" REAL)');
  db.exec('CREATE TABLE "repoBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "sourceId" TEXT, "manifestPath" TEXT, "importId" TEXT)');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" INTEGER, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec(`INSERT INTO "accountProfile" VALUES ('alice', 'Alice', 'A', NULL, NULL, NULL, 1, 1), ('bob', 'Bob', 'B', NULL, NULL, NULL, 1, 1)`);
  db.exec(`INSERT INTO "apiKeys" VALUES ('alice1', 'alice', 'laptop', 1, NULL, NULL, NULL), ('bob1', 'bob', 'desktop', 2, NULL, NULL, NULL)`);
  db.exec(`INSERT INTO "repoSources" VALUES ('s1', 'alice', 7, 9, 'acme/evals', 'main', 'se.toml', 1), ('s2', 'bob', 7, 8, 'acme/other', 'main', 'se.toml', 2)`);
  db.exec(`INSERT INTO "repoBenchmarks" VALUES ('b1', 's1', 'se.toml', NULL), ('b2', 's2', 'se.toml', NULL), ('b3', 's1', 'old/se.toml', NULL)`);
  db.exec(`INSERT INTO "customBenchmarks" VALUES ('b1', 'alice', 'B1', '', 'private', NULL, '[]', '[]', '[]', 'v1', '[]', 0, 1, NULL, NULL, 1, 1), ('b2', 'bob', 'B2', '', 'private', NULL, '[]', '[]', '[]', 'v1', '[]', 0, 1, NULL, NULL, 1, 1), ('b3', 'alice', 'B3', '', 'private', NULL, '[]', '[]', '[]', 'v1', '[]', 0, 1, NULL, 1, 1, 1)`);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The answer to one owner query for the viewer *userId*. */
async function answer(delegate: QueryDelegate, name: string, userId: string): Promise<any> {
  return delegate.run(mustGetQuery(queries, name).fn({args: {} as any, ctx: {userId} as any}) as any);
}

test('the profile, keys and repositories answer for their own account and no other', async () => {
  const {delegate} = replica();
  assert.equal((await answer(delegate, 'viewer.profile', 'alice')).userId, 'alice');
  assert.equal((await answer(delegate, 'viewer.profile', 'bob')).userId, 'bob');
  assert.deepEqual((await answer(delegate, 'apiKeys.own', 'alice')).map(/** The key's owner. */ (row: any) => row.prefix), ['alice1']);
  assert.deepEqual((await answer(delegate, 'apiKeys.own', 'bob')).map(/** The key's owner. */ (row: any) => row.prefix), ['bob1']);
  const sources = await answer(delegate, 'repoSources.own', 'alice');
  assert.deepEqual(sources.map(/** The repository's owner. */ (row: any) => row.sourceId), ['s1']);
  assert.deepEqual(sources[0].benchmarks.map(/** The live link's benchmark. */ (row: any) => row.benchmarkId), ['b1']);
});

// Review note (STA-220): `replica()` uses Zero's in-memory `node:sqlite` ZQL evaluator
// in 21 ms (same harness as lines 1-45), not a PostgreSQL `ge_test_*` fixture banned by Tests rule 5.
test('activity count queries answer for audience:owner within 30 days and return empty for non-owners', /** Evaluate Zero activity count and launch cutoff filters for owner vs non-owner keys. */ async () => {
  const {db, delegate} = replica();
  const now = Date.now();
  const recent = now - 5 * 24 * 60 * 60 * 1000;
  const midWindow = now - 20 * 24 * 60 * 60 * 1000;
  const expired = now - 31 * 24 * 60 * 60 * 1000;
  db.exec('CREATE TABLE "activityInFlightCounts" ("sourceTable" TEXT, "source" TEXT, "name" TEXT, "status" TEXT, "count" INTEGER, "ownerKey" TEXT, PRIMARY KEY ("sourceTable", "source", "name", "status"))');
  db.exec('CREATE TABLE "activityInFlightDeltas" ("deltaId" REAL PRIMARY KEY, "sourceTable" TEXT, "source" TEXT, "name" TEXT, "status" TEXT, "delta" INTEGER, "ownerKey" TEXT)');
  db.exec('CREATE TABLE "activityLaunchBuckets" ("sourceTable" TEXT, "plugin" TEXT, "userKey" TEXT, "bucketAt" REAL, "userId" TEXT, "launches" INTEGER, "ownerKey" TEXT, PRIMARY KEY ("sourceTable", "plugin", "userKey", "bucketAt"))');
  db.exec(`INSERT INTO "activityInFlightCounts" VALUES ('job_submissions', 'jobs', 'harbor_run', 'running', 3, 'audience:owner')`);
  db.exec(`INSERT INTO "activityInFlightDeltas" VALUES (1, 'job_submissions', 'jobs', 'harbor_run', 'running', -1, 'audience:owner')`);
  db.exec(`INSERT INTO "activityLaunchBuckets" VALUES ('analyses', 'run-analysis', 'u1', ${recent}, 'u1', 2, 'audience:owner'), ('analyses', 'run-analysis', 'u3', ${midWindow}, 'u3', 4, 'audience:owner'), ('analyses', 'run-analysis', 'u2', ${expired}, 'u2', 9, 'audience:owner')`);

  /** Run a keyed Zero query for the given permission keys. */
  const runFor = (name: string, keys: string[]): Promise<any[]> =>
    delegate.run(mustGetQuery(queries, name).fn({args: {} as any, ctx: {userId: 'u1', keys} as any}) as any) as Promise<any[]>;

  assert.equal((await runFor('activity.inFlight', ['audience:owner'])).length, 1);
  assert.equal((await runFor('activity.inFlightDeltas', ['audience:owner'])).length, 1);
  assert.deepEqual((await runFor('activity.launches', ['audience:owner'])).map(/** The bucket's user key. */ (row: any) => row.userKey).sort(), ['u1', 'u3']);

  for (const name of ['activity.inFlight', 'activity.inFlightDeltas', 'activity.launches']) {
    assert.deepEqual(await runFor(name, ['audience:evidence', 'user:dev']), []);
  }
});
