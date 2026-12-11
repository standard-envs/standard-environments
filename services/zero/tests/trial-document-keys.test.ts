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
const BENCHMARK = 'abcdef00-0000-4000-8000-000000000020';
/** A public task's trial, the viewer's own owner-only trial, one of a shared run, a grading of the viewer's run, a stranger's and one with no key row yet. */
const OPEN = 'abcdef00-0000-4000-8000-000000000021';
const OWN = 'abcdef00-0000-4000-8000-000000000022';
const SHARED = 'abcdef00-0000-4000-8000-000000000023';
const GRADING = 'abcdef00-0000-4000-8000-000000000024';
const CLOSED = 'abcdef00-0000-4000-8000-000000000025';
const UNKEYED = 'abcdef00-0000-4000-8000-000000000026';
/** Each trial's stored keys, as `trial_keys.py` writes them: an owner-only trial holds its submitter's key and no other. */
const HELD: Record<string, string[]> = {
  [OPEN]: ['audience:evidence', 'audience:signed_in', 'user:stranger'],
  [OWN]: ['user:viewer'],
  [SHARED]: ['audience:evidence', 'user:stranger', `bench:${BENCHMARK}`, `bench_owner:${BENCHMARK}`],
  [GRADING]: ['audience:evidence', 'user:stranger', 'user:viewer'],
  [CLOSED]: ['audience:evidence', 'user:stranger'],
};
const EVERY = [OPEN, OWN, SHARED, GRADING, CLOSED, UNKEYED];
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];
const PATH = 'agent/trajectory.json';

/** An in-memory replica of the trial document, key and scrub owner tables under the schema's own names, every document ready and unscrubbed. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "trialDisplay" ("trialId" TEXT, "artifactPath" TEXT, "revision" TEXT, "sourceRevision" TEXT, "projectorVersion" REAL, "scrubVersion" REAL, "scrubFingerprint" TEXT, "scrubOwnerId" TEXT, "scrubGeneration" REAL, "state" TEXT, "metadata" TEXT, "chunkCount" REAL, "totalBytes" REAL, "reason" TEXT, "updatedAt" REAL, PRIMARY KEY ("trialId", "artifactPath"))');
  db.exec('CREATE TABLE "trialKeys" ("trialId" TEXT, "key" TEXT, PRIMARY KEY ("trialId", "key"))');
  db.exec('CREATE TABLE "scrubOwners" ("userId" TEXT PRIMARY KEY, "displayName" TEXT, "role" TEXT, "displayScrubGeneration" REAL, "permissionsGeneration" REAL)');
  for (const id of EVERY) db.prepare('INSERT INTO "trialDisplay" VALUES (?, ?, ?, ?, 2, 3, ?, NULL, 0, ?, ?, 1, 1, NULL, 1)').run(id, PATH, 'r', 's', 'f', 'ready', '{}');
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "trialKeys" VALUES (?, ?)').run(id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The trials out of *asked* whose document a viewer holding *keys* is given; no keys is a client's own evaluation. */
async function opened(delegate: QueryDelegate, keys?: string[], asked = EVERY): Promise<string[]> {
  const given: string[] = [];
  for (const trialId of asked) {
    const row = await delegate.run(mustGetQuery(queries, 'trials.display').fn({args: {trialId, artifactPath: PATH} as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
    if (row) given.push((row as any).trialId);
  }
  return given;
}

/** The stored keys are the whole grant: a document is given when its trial holds one of the viewer's keys. */
test('a trial document is given for a trial holding one of the viewer\'s keys and for no other', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate, VIEWER), [OPEN, OWN, GRADING]);
  assert.deepEqual(await opened(delegate, [...VIEWER, `bench:${BENCHMARK}`]), [OPEN, OWN, SHARED, GRADING]);
  assert.deepEqual(await opened(delegate, ['audience:public']), []);
});

/** An operator holds the evidence key and not the owner-only trial's one key, so that trial stays its submitter's. */
test('an operator is given every trial but another account\'s owner-only one', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate, ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator']), [OPEN, SHARED, GRADING, CLOSED]);
});

/** A key the database removes closes the document at the next evaluation, and a key it adds opens one. */
test('a trial document follows its trial\'s key rows as they change', async () => {
  const {db, delegate} = replica();
  db.prepare('DELETE FROM "trialKeys" WHERE "trialId" = ? AND "key" = ?').run(GRADING, 'user:viewer');
  db.prepare('INSERT INTO "trialKeys" VALUES (?, ?)').run(CLOSED, 'user:viewer');
  db.prepare('INSERT INTO "trialKeys" VALUES (?, ?)').run(UNKEYED, 'audience:signed_in');
  assert.deepEqual(await opened(delegate, VIEWER), [OPEN, OWN, CLOSED, UNKEYED]);
});

/** A held key opens no document that is unready or of another version, and stays open when the scrub generation moved on. */
test('a held key gives no document that is unready or of another version, and keeps ready rows across scrub generations', async () => {
  const {db, delegate} = replica();
  db.prepare('INSERT INTO "scrubOwners" VALUES (?, ?, ?, ?, ?)').run('stranger', null, 'contributor', 4, 0);
  db.prepare('UPDATE "trialDisplay" SET "state" = ? WHERE "trialId" = ?').run('pending', OPEN);
  db.prepare('UPDATE "trialDisplay" SET "scrubVersion" = 1 WHERE "trialId" = ?').run(OWN);
  db.prepare('UPDATE "trialDisplay" SET "scrubOwnerId" = ?, "scrubGeneration" = 3 WHERE "trialId" = ?').run('stranger', GRADING);
  db.prepare('UPDATE "trialDisplay" SET "scrubOwnerId" = ?, "scrubGeneration" = 3 WHERE "trialId" = ?').run('stranger', CLOSED);
  assert.deepEqual(await opened(delegate, VIEWER), [GRADING]);
  // A stranger lacking the trial's key still receives nothing even with ready rows.
  assert.deepEqual(await opened(delegate, ['user:other']), []);
});

/** The client holds no keys, so its own evaluation must not drop a document the server already synced. */
test('a client evaluating a trial document without keys keeps every synced row', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate), EVERY);
});
