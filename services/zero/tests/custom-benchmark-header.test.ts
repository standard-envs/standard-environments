import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {benchmarkFlags} from '../src/benchmark-flags.ts';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; other log methods drop output. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});

const benchmarkId = '11111111-1111-4111-8111-111111111111';
const listingId = '22222222-2222-4222-8222-222222222222';

/** Build an in-memory SQLite Zero replica seeded with custom benchmark header rows. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" REAL, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec('CREATE TABLE "customBenchmarkKeys" ("benchmarkId" TEXT, "key" TEXT, PRIMARY KEY ("benchmarkId", "key"))');
  db.exec('CREATE TABLE "customBenchmarkShares" ("benchmarkId" TEXT, "userId" TEXT, "canEdit" INTEGER, PRIMARY KEY ("benchmarkId", "userId"))');
  db.exec('CREATE TABLE "customBenchmarkUnapprovedCounts" ("benchmarkId" TEXT, "key" TEXT, "taskCount" REAL, PRIMARY KEY ("benchmarkId", "key"))');
  db.exec('CREATE TABLE "publicBenchmarks" ("listingId" TEXT PRIMARY KEY, "benchmarkId" TEXT UNIQUE, "listedAt" REAL, "refreshedAt" REAL)');
  db.exec('CREATE TABLE "customBenchmarkBehindForks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "hasUpdates" INTEGER)');

  db.prepare(
    'INSERT INTO "customBenchmarks" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
  ).run(
    benchmarkId, 'owner-1', 'Zero Header', 'Replicated header', 'private', null,
    JSON.stringify(['software_engineering']), JSON.stringify(['tool_use']), JSON.stringify([]),
    'v1', JSON.stringify(['alpha']), 2, 1, null, null, 2000, 1000,
  );
  db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(benchmarkId, 'audience:evidence');
  db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(benchmarkId, `bench:${benchmarkId}`);
  db.prepare('INSERT INTO "customBenchmarkShares" VALUES (?, ?, ?)').run(benchmarkId, 'editor-1', 1);
  db.prepare('INSERT INTO "customBenchmarkShares" VALUES (?, ?, ?)').run(benchmarkId, 'viewer-1', 0);
  db.prepare('INSERT INTO "customBenchmarkUnapprovedCounts" VALUES (?, ?, ?)').run(benchmarkId, 'audience:evidence', 1);
  db.prepare('INSERT INTO "customBenchmarkUnapprovedCounts" VALUES (?, ?, ?)').run(benchmarkId, 'user:owner-1', 1);
  db.prepare('INSERT INTO "publicBenchmarks" VALUES (?, ?, ?, ?)').run(listingId, benchmarkId, 3000, 4000);
  db.prepare('INSERT INTO "customBenchmarkBehindForks" VALUES (?, ?, ?)').run(benchmarkId, 'owner-1', 1);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** Run `customBenchmarks.get` against the in-memory SQLite replica for *ctx*. */
async function readBenchmark(delegate: QueryDelegate, ctx: SyncContext) {
  return (await delegate.run(mustGetQuery(queries, 'customBenchmarks.get').fn({args: {benchmarkId} as any, ctx}) as any)) as any;
}

test('customBenchmarks.get scopes share, unapproved count, and admin listing timestamps per viewer', /** Verify viewer-scoped keys, share grants, counts, and admin listings. */ async () => {
  const {delegate} = replica();
  const ownerRow = await readBenchmark(delegate, {
    userId: 'owner-1', keys: ['audience:signed_in', 'user:owner-1', `bench:${benchmarkId}`],
  });
  assert.ok(ownerRow);
  assert.equal(ownerRow.publicListing, undefined);
  assert.deepEqual([...ownerRow.viewerShare], []);
  assert.equal(ownerRow.approvedTaskCount, 2);
  assert.equal(ownerRow.hasPrompts, true);
  assert.equal(ownerRow.behindForks?.ownerId, 'owner-1');
  assert.equal(ownerRow.behindForks?.hasUpdates, true);
  assert.deepEqual(
    [...ownerRow.unapprovedCounts].map(/** Pick key and count. */ (c: any) => [c.key, c.taskCount]),
    [['user:owner-1', 1]],
  );

  const editorRow = await readBenchmark(delegate, {
    userId: 'editor-1', keys: ['audience:signed_in', 'user:editor-1', `bench:${benchmarkId}`],
  });
  assert.ok(editorRow);
  assert.equal(editorRow.publicListing, undefined);
  assert.equal(editorRow.behindForks, undefined);
  assert.deepEqual([...editorRow.unapprovedCounts], []);
  assert.deepEqual(
    [...editorRow.viewerShare].map(/** Pick share user and edit flag. */ (s: any) => [s.userId, s.canEdit]),
    [['editor-1', true]],
  );

  const adminOwnerRow = await readBenchmark(delegate, {userId: 'owner-1', keys: ['audience:evidence', 'user:owner-1']});
  assert.ok(adminOwnerRow);
  assert.equal(adminOwnerRow.publicListing?.listedAt, 3000);
  assert.equal(adminOwnerRow.publicListing?.refreshedAt, 4000);
  assert.equal(adminOwnerRow.behindForks?.hasUpdates, true);
  assert.deepEqual(
    [...adminOwnerRow.unapprovedCounts].map(/** Pick key and count. */ (c: any) => [c.key, c.taskCount]),
    [['audience:evidence', 1]],
  );

  const otherAdminRow = await readBenchmark(delegate, {userId: 'admin-2', keys: ['audience:evidence', 'user:admin-2']});
  assert.ok(otherAdminRow);
  assert.equal(otherAdminRow.publicListing?.listedAt, 3000);
  assert.equal(otherAdminRow.behindForks, undefined);

  const strangerRow = await readBenchmark(delegate, {userId: 'stranger-1', keys: ['bench:open']});
  assert.equal(strangerRow, undefined);

  const publicId = '33333333-3333-4333-8333-333333333333';
  const archivedPublicId = '44444444-4444-4444-8444-444444444444';
  const deletingPublicId = '55555555-5555-4555-8555-555555555555';
  const {db, delegate: publicDelegate} = replica();
  for (const [id, archivedAt, deletionAt, openKey] of [
    [publicId, null, null, true],
    [archivedPublicId, 9000, null, false],
    [deletingPublicId, null, 9500, false],
  ] as const) {
    db.prepare(
      'INSERT INTO "customBenchmarks" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
    ).run(
      id, 'owner-1', `Public ${id}`, 'Public benchmark', 'public', 1500,
      JSON.stringify(['software_engineering']), JSON.stringify(['tool_use']), JSON.stringify([]),
      'v1', JSON.stringify([]), 3, 0, deletionAt, archivedAt, 2000, 1000,
    );
    db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(id, `bench:${id}`);
    if (openKey) db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(id, 'bench:open');
  }
  const readById = /** Query `customBenchmarks.get` for *id* under a viewer with `bench:open`. */ async (id: string) =>
    (await publicDelegate.run(
      mustGetQuery(queries, 'customBenchmarks.get').fn({
        args: {benchmarkId: id} as any,
        ctx: {userId: 'viewer-2', keys: ['audience:signed_in', 'bench:open']},
      }) as any,
    )) as any;
  const openRow = await readById(publicId);
  assert.equal(openRow?.benchmarkId, publicId);
  assert.equal(openRow?.visibility, 'public');
  assert.equal(await readById(archivedPublicId), undefined);
  assert.equal(await readById(deletingPublicId), undefined);
});

test('benchmarkFlags matches custom_benchmark_reads rules across roles and lifecycle states', /** Assert parity between TypeScript and Python permission flag derivations. */ () => {
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'private', archivedAt: null, deletionStartedAt: null,
      viewerUserId: 'u1', viewerRole: 'contributor', shareCanEdit: false, member: false,
    }),
    {canEdit: true, canShare: true, canLaunch: true, canPublish: false, locked: false},
  );
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'public', archivedAt: null, deletionStartedAt: null,
      viewerUserId: 'u2', viewerRole: 'lab', shareCanEdit: true, member: false,
    }),
    {canEdit: false, canShare: false, canLaunch: true, canPublish: false, locked: true},
  );
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'public', archivedAt: 123, deletionStartedAt: null,
      viewerUserId: 'admin-1', viewerRole: 'dev', shareCanEdit: false, member: false,
    }),
    {canEdit: false, canShare: true, canLaunch: false, canPublish: true, locked: false},
  );
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'private', archivedAt: null, deletionStartedAt: null,
      viewerUserId: 'admin-1', viewerRole: 'dev', shareCanEdit: false, member: false,
    }),
    {canEdit: true, canShare: true, canLaunch: true, canPublish: true, locked: false},
  );
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'private', archivedAt: null, deletionStartedAt: null,
      viewerUserId: 'u2', viewerRole: 'contributor', shareCanEdit: true, member: false,
    }),
    {canEdit: true, canShare: false, canLaunch: true, canPublish: false, locked: false},
  );
  assert.deepEqual(
    benchmarkFlags({
      ownerId: 'u1', visibility: 'private', archivedAt: null, deletionStartedAt: null,
      viewerUserId: 'u2', viewerRole: 'contributor', shareCanEdit: false, member: false,
    }),
    {canEdit: false, canShare: false, canLaunch: false, canPublish: false, locked: false},
  );
  const asMember = /** The flags of a member of the private benchmark's organization. */ (archivedAt: number | null) => benchmarkFlags({
    ownerId: 'u1', visibility: 'private', archivedAt, deletionStartedAt: null,
    viewerUserId: 'u2', viewerRole: 'contributor', shareCanEdit: false, member: true,
  });
  assert.deepEqual(asMember(null), {canEdit: false, canShare: false, canLaunch: true, canPublish: false, locked: false});
  assert.equal(asMember(123).canLaunch, false);
});

test('customBenchmarks.get returns only the organization keys the viewer holds', /** A member's row says so; a sharee's does not. */ async () => {
  const {db, delegate} = replica();
  for (const key of ['org_member:acme', 'org_member:other']) db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(benchmarkId, key);
  const held = /** The keys on the row a viewer holding *keys* reads. */ async (...keys: string[]) =>
    [...(await readBenchmark(delegate, {userId: 'u', keys})).keys].map(/** The key alone. */ (row: any) => row.key);
  assert.deepEqual(await held('user:u', 'org_member:acme'), ['org_member:acme']);
  assert.deepEqual(await held('user:u', `bench:${benchmarkId}`), []);
  assert.equal(await readBenchmark(delegate, {userId: 'u', keys: ['user:u', 'org_member:unrelated']}), undefined);
});

test('community returns only live public benchmarks in publication order', /** Read only current public rows. */ async () => {
  const {db, delegate} = replica();
  const rows = [
    ['33333333-3333-4333-8333-333333333333', 'public', 1500, null, null],
    ['44444444-4444-4444-8444-444444444444', 'public', 2500, null, null],
    ['55555555-5555-4555-8555-555555555555', 'public', 3500, 100, null],
    ['66666666-6666-4666-8666-666666666666', 'public', 4500, null, 100],
    ['77777777-7777-4777-8777-777777777777', 'private', null, null, null],
  ] as const;
  for (const [id, visibility, publishedAt, archivedAt, deletionAt] of rows) {
    db.prepare('INSERT INTO "customBenchmarks" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)')
      .run(id, 'owner-1', id, '', visibility, publishedAt, '[]', '[]', '[]', 'v1', '[]', 0, 0, deletionAt, archivedAt, 1, 1);
    db.prepare('INSERT INTO "customBenchmarkKeys" VALUES (?, ?)').run(id, 'bench:open');
  }
  db.prepare('INSERT INTO "customBenchmarkShares" VALUES (?, ?, ?)').run(rows[0][0], 'viewer-1', 1);
  db.prepare('INSERT INTO "customBenchmarkShares" VALUES (?, ?, ?)').run(rows[0][0], 'other', 1);
  db.prepare('INSERT INTO "customBenchmarkUnapprovedCounts" VALUES (?, ?, ?)').run(rows[0][0], 'user:viewer-1', 1);
  db.prepare('INSERT INTO "customBenchmarkUnapprovedCounts" VALUES (?, ?, ?)').run(rows[0][0], 'user:other', 2);
  const query = mustGetQuery(queries, 'customBenchmarks.community');
  const result = await delegate.run(query.fn({args: {}, ctx: {userId: 'viewer-1', keys: ['audience:signed_in', 'bench:open', 'user:viewer-1']}}) as any) as any[];
  assert.deepEqual(result.map(/** Select each returned id. */ row => row.benchmarkId), [rows[1][0], rows[0][0]]);
  assert.deepEqual([...result[1].viewerShare].map(/** Select the share owner. */ (share: any) => share.userId), ['viewer-1']);
  assert.deepEqual([...result[1].unapprovedCounts].map(/** Select the count key. */ (count: any) => count.key), ['user:viewer-1']);
  const denied = await delegate.run(query.fn({args: {}, ctx: {userId: 'stranger', keys: ['audience:signed_in']}}) as any) as any[];
  assert.deepEqual(denied, []);
});
