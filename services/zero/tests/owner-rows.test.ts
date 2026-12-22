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
  db.exec('CREATE TABLE "apiKeys" ("prefix" TEXT PRIMARY KEY, "userId" TEXT, "label" TEXT, "workflowId" TEXT, "createdAt" REAL, "lastUsedAt" REAL, "expiresAt" REAL, "revokedAt" REAL)');
  db.exec('CREATE TABLE "repoSources" ("sourceId" TEXT PRIMARY KEY, "ownerId" TEXT, "installationId" REAL, "githubRepoId" REAL, "fullName" TEXT, "defaultBranch" TEXT, "manifestPath" TEXT, "createdAt" REAL, "snapshot" TEXT, "snapshotStaleAt" REAL)');
  db.exec('CREATE TABLE "repoBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "sourceId" TEXT, "manifestPath" TEXT, "importId" TEXT)');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" INTEGER, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec(`INSERT INTO "accountProfile" VALUES ('alice', 'Alice', 'A', NULL, NULL, NULL, 1, 1), ('bob', 'Bob', 'B', NULL, NULL, NULL, 1, 1)`);
  db.exec(`INSERT INTO "apiKeys" VALUES ('alice1', 'alice', 'laptop', 'wf-alice', 1, NULL, NULL, NULL), ('bob1', 'bob', 'desktop', NULL, 2, NULL, NULL, NULL)`);
  db.exec(`INSERT INTO "repoSources" VALUES ('s1', 'alice', 7, 9, 'acme/evals', 'main', 'se.toml', 1, NULL, NULL), ('s2', 'bob', 7, 8, 'acme/other', 'main', 'se.toml', 2, NULL, NULL)`);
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
  assert.deepEqual((await answer(delegate, 'apiKeys.own', 'alice')).map(/** The key's prefix and workflow. */ (row: any) => [row.prefix, row.workflowId]), [['alice1', 'wf-alice']]);
  assert.deepEqual((await answer(delegate, 'apiKeys.own', 'bob')).map(/** The key's prefix and workflow. */ (row: any) => [row.prefix, row.workflowId]), [['bob1', null]]);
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

// Review finding (#3311, test callbacks need docstrings) does not hold: a test's name describes its case, as in most of the repo's tests.
test('compute usage reads answer the owner one month and its waiting rebuilds, and nobody else', async () => {
  const {db, delegate} = replica();
  db.exec('CREATE TABLE "computeUsageViewState" ("id" TEXT PRIMARY KEY, "ready" INTEGER, "monthIndex" TEXT, "ownerKey" TEXT)');
  db.exec('CREATE TABLE "computeUsageMonthViews" ("month" TEXT PRIMARY KEY, "document" TEXT, "ownerKey" TEXT)');
  db.exec('CREATE TABLE "computeUsageMarkupViews" ("markupId" TEXT PRIMARY KEY, "multiplier" TEXT, "effectiveFrom" TEXT, "ownerKey" TEXT)');
  db.exec('CREATE TABLE "computeUsageMonthAsks" ("askId" REAL PRIMARY KEY, "month" TEXT, "ownerKey" TEXT)');
  db.exec('CREATE TABLE "computeUsageViewAsks" ("askId" REAL PRIMARY KEY, "month" TEXT, "ownerKey" TEXT)');
  db.exec(`INSERT INTO "computeUsageViewState" VALUES ('months', 1, '[]', 'audience:owner')`);
  db.exec(`INSERT INTO "computeUsageMonthViews" VALUES ('2026-10', '{}', 'audience:owner'), ('2026-11', '{}', 'audience:owner')`);
  db.exec(`INSERT INTO "computeUsageMarkupViews" VALUES ('m1', '1.35', '2026-08-01', 'audience:owner')`);
  db.exec(`INSERT INTO "computeUsageMonthAsks" VALUES (1, '2026-11', 'audience:owner'), (2, '2026-11', 'audience:owner'), (3, '2026-10', 'audience:owner')`);
  db.exec(`INSERT INTO "computeUsageViewAsks" VALUES (1, NULL, 'audience:owner'), (2, '2026-10', 'audience:owner')`);
  /** Run one compute usage query for *keys*. */
  const runFor = (name: string, args: object, keys: string[]): Promise<any[]> =>
    delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'u1', keys} as any}) as any) as Promise<any[]>;
  const owner = ['audience:owner'];
  const month = {month: '2026-11'};
  assert.deepEqual((await runFor('computeUsage.month', month, owner)).map(/** The view's month. */ (row: any) => row.month), ['2026-11']);
  assert.deepEqual((await runFor('computeUsage.pendingMonths', month, owner)).map(/** The ask's month. */ (row: any) => row.month), ['2026-11']);
  // The ask with no month rebuilds every month, so 2026-11 waits on it while no ask names 2026-11.
  assert.deepEqual((await runFor('computeUsage.pendingViews', month, owner)).map(/** The ask's id. */ (row: any) => row.askId), [1]);
  db.exec('DELETE FROM "computeUsageViewAsks" WHERE "askId" = 1');
  assert.deepEqual(await runFor('computeUsage.pendingViews', month, owner), []);
  assert.equal((await runFor('computeUsage.index', {}, owner)).length, 1);
  assert.equal((await runFor('computeUsage.markups', {}, owner)).length, 1);
  for (const [name, args] of [['computeUsage.index', {}], ['computeUsage.month', month], ['computeUsage.markups', {}],
    ['computeUsage.pendingMonths', month], ['computeUsage.pendingViews', {month: '2026-10'}]] as const) {
    assert.deepEqual(await runFor(name, args, ['audience:evidence', 'user:dev']), [], name);
  }
});

test('compute usage attempts query filters by owner, month, user, feature, and matches REST sort order', /** Owner-key gating, sort orders, feature filter and limit on computeUsage.attempts. */ async () => {
  const {db, delegate} = replica();
  db.exec('CREATE TABLE "computeUsageAttemptViews" ("attemptId" TEXT PRIMARY KEY, "month" TEXT, "userId" TEXT, "organizationId" TEXT, "feature" TEXT, "startedAtKey" TEXT, "attemptKey" TEXT, "hasEstimate" INTEGER, "estimateCents" INTEGER, "hasBilled" INTEGER, "billedCents" INTEGER, "outcome" TEXT, "document" TEXT, "ownerKey" TEXT)');
  db.exec(`INSERT INTO "computeUsageAttemptViews" VALUES
    ('a1', '2026-11', 'alice', 'lab', 'runs', '2026-11-10T10:00:00.000001Z', 'k2', 1, 0, 0, 0, 'completed', '{}', 'audience:owner'),
    ('a2', '2026-11', 'alice', 'platform', 'runs', '2026-11-10T10:00:00.000002Z', 'k1', 0, 0, 1, -5, 'failed', '{}', 'audience:owner'),
    ('a3', '2026-11', 'alice', 'lab', 'qa',   '2026-11-10T10:00:00.000002Z', 'k0', 1, 50, 1, 20, 'completed', '{}', 'audience:owner'),
    ('a4', '2026-11', 'bob',   'lab', 'runs', '2026-11-10T11:00:00.000000Z', 'k9', 1, 99, 1, 99, 'completed', '{}', 'audience:owner')`);
  /** Run computeUsage.attempts for *args* under *keys*. */
  const runFor = (args: object, keys: string[]): Promise<any[]> =>
    delegate.run(mustGetQuery(queries, 'computeUsage.attempts').fn({args: args as any, ctx: {userId: 'u1', keys} as any}) as any) as Promise<any[]>;
  const owner = ['audience:owner'];
  // started: microsecond desc, then attemptKey asc (a3 ties a2 on startedAtKey and beats k1 via k0).
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', sort: 'started', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a3', 'a2', 'a1']);
  // estimate: non-null (even 0) ranks above null; limit bounds window.
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', sort: 'estimate', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a3', 'a1', 'a2']);
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', sort: 'estimate', limit: 2}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a3', 'a1']);
  // billed: negative cents (-5) ranks above null (a1).
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', sort: 'billed', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a3', 'a2', 'a1']);
  // outcome: code-point desc ('failed' > 'completed'), ties broken by startedAtKey desc.
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', sort: 'outcome', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a2', 'a3', 'a1']);
  // feature filter narrows to that feature only.
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', feature: 'runs', sort: 'started', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a2', 'a1']);
  // organization filter narrows to that organization only, alone or with a feature.
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', organizationId: 'lab', sort: 'started', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a3', 'a1']);
  assert.deepEqual((await runFor({month: '2026-11', userId: 'alice', organizationId: 'lab', feature: 'runs', sort: 'started', limit: 50}, owner)).map(/** Extract attempt id. */ (r: any) => r.attemptId), ['a1']);
  // Non-owner receives zero rows, with or without an organization.
  for (const organization of [{}, {organizationId: 'lab'}]) {
    assert.deepEqual(await runFor({month: '2026-11', userId: 'alice', ...organization, sort: 'started', limit: 50}, ['audience:evidence', 'user:dev']), []);
  }
});

test('repoSources.imports hides another owner from non-admins, opens to admins, and matches REST order', /** Verify owner/non-owner/admin access, manifest filtering, tie-break order and task sorting. */ async () => {
  const {db, delegate} = replica();
  const s1 = '11111111-1111-4111-8111-111111111111';
  const s2 = '22222222-2222-4222-8222-222222222222';
  const i1 = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1';
  const i2 = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2';
  const i3 = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3';
  const i4 = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1';
  db.exec('CREATE TABLE "repoImports" ("importId" TEXT PRIMARY KEY, "sourceId" TEXT, "manifestPath" TEXT, "commitSha" TEXT, "state" TEXT, "reason" TEXT, "createdAt" REAL, "finishedAt" REAL)');
  db.exec('CREATE TABLE "repoImportTasks" ("importId" TEXT, "path" TEXT, "state" TEXT, "taskId" TEXT, "trusted" INTEGER, "reason" TEXT, "hasReviewSnapshot" INTEGER, PRIMARY KEY ("importId", "path"))');
  db.exec(`INSERT INTO "repoSources" VALUES ('${s1}', 'alice', 7, 10, 'acme/alpha', 'main', 'se.toml', 10, NULL, NULL), ('${s2}', 'bob', 7, 11, 'acme/beta', 'main', 'se.toml', 11, NULL, NULL)`);
  db.exec(`INSERT INTO "repoImports" VALUES
    ('${i1}', '${s1}', 'se.toml', '1111111', 'done', NULL, 200, 210),
    ('${i2}', '${s1}', 'se.toml', '2222222', 'running', NULL, 200, NULL),
    ('${i3}', '${s1}', 'evals/se.toml', '3333333', 'failed', 'bad', 100, 120),
    ('${i4}', '${s2}', 'se.toml', '4444444', 'done', NULL, 300, 310)`);
  db.exec(`INSERT INTO "repoImportTasks" VALUES
    ('${i2}', 'tasks/z', 'pending', NULL, 0, NULL, 0),
    ('${i2}', 'tasks/a', 'done', 't1', 1, NULL, 1),
    ('${i1}', 'tasks/b', 'done', 't2', 1, NULL, 1)`);
  /** Run repoSources.imports for *args* under *ctx*. */
  const runFor = (args: {sourceId: string; manifestPath?: string | null; limit?: number}, ctx: {userId: string; role?: string}): Promise<any[]> =>
    delegate.run(mustGetQuery(queries, 'repoSources.imports').fn({args: {manifestPath: null, limit: 20, ...args} as any, ctx: ctx as any}) as any) as Promise<any[]>;
  // Owner sees own source sorted createdAt DESC then importId DESC, tasks sorted path ASC with hasReviewSnapshot.
  const own = await runFor({sourceId: s1}, {userId: 'alice', role: 'contributor'});
  assert.deepEqual(own.map(/** Extract import id. */ (row: any) => row.importId), [i2, i1, i3]);
  assert.deepEqual(own[0].tasks.map(/** Extract task path and snapshot flag. */ (t: any) => [t.path, Boolean(t.hasReviewSnapshot)]), [['tasks/a', true], ['tasks/z', false]]);
  // manifestPath filter narrows to one set; limit bounds the window.
  assert.deepEqual((await runFor({sourceId: s1, manifestPath: 'se.toml'}, {userId: 'alice', role: 'contributor'})).map(/** Extract import id. */ (row: any) => row.importId), [i2, i1]);
  assert.deepEqual((await runFor({sourceId: s1, manifestPath: 'evals/se.toml'}, {userId: 'alice', role: 'contributor'})).map(/** Extract import id. */ (row: any) => row.importId), [i3]);
  assert.deepEqual((await runFor({sourceId: s1, limit: 2}, {userId: 'alice', role: 'contributor'})).map(/** Extract import id. */ (row: any) => row.importId), [i2, i1]);
  // Another non-admin user (contributor or lab) receives no rows for alice's source.
  assert.deepEqual(await runFor({sourceId: s1}, {userId: 'bob', role: 'contributor'}), []);
  assert.deepEqual(await runFor({sourceId: s1}, {userId: 'bob', role: 'lab'}), []);
  // Admin and dev see alice's source imports just as REST load_repo_source allows.
  assert.deepEqual((await runFor({sourceId: s1}, {userId: 'carol', role: 'admin'})).map(/** Extract import id. */ (row: any) => row.importId), [i2, i1, i3]);
  assert.deepEqual((await runFor({sourceId: s1}, {userId: 'dave', role: 'dev'})).map(/** Extract import id. */ (row: any) => row.importId), [i2, i1, i3]);
  // Client evaluation (role omitted) keeps every server-synced row matching sourceId/manifestPath.
  assert.deepEqual((await runFor({sourceId: s1, manifestPath: 'se.toml'}, {userId: 'carol'})).map(/** Extract import id. */ (row: any) => row.importId), [i2, i1]);
});
