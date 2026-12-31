import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const BENCHMARK = 'abcdef00-0000-4000-8000-000000000010';
/** A task every account reads, the viewer's own, one shared with the viewer, a benchmark member, a stranger's and one with no key row yet. */
const OPEN = 'abcdef00-0000-4000-8000-000000000011';
const OWN = 'abcdef00-0000-4000-8000-000000000012';
const SHARED = 'abcdef00-0000-4000-8000-000000000013';
const MEMBER = 'abcdef00-0000-4000-8000-000000000014';
const CLOSED = 'abcdef00-0000-4000-8000-000000000015';
const UNKEYED = 'abcdef00-0000-4000-8000-000000000016';
/** Each task's stored keys, as `task_keys.py` writes them: the operators' always, then the signed-in key, or the author's, each share's and each benchmark's. */
const HELD: Record<string, string[]> = {
  [OPEN]: ['audience:evidence', 'audience:signed_in'],
  [OWN]: ['audience:evidence', 'user:viewer'],
  [SHARED]: ['audience:evidence', 'user:stranger', 'user:viewer'],
  [MEMBER]: ['audience:evidence', 'user:stranger', `bench:${BENCHMARK}`],
  [CLOSED]: ['audience:evidence', 'user:stranger'],
};
const EVERY = [OPEN, OWN, SHARED, MEMBER, CLOSED, UNKEYED];
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];

/** An in-memory replica of the task document and key tables under the schema's own names, every document ready. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "taskDisplay" ("taskId" TEXT PRIMARY KEY, "sourceDigest" TEXT, "archiveDigest" TEXT, "sourceRevision" TEXT, "projectorVersion" REAL, "state" TEXT, "document" TEXT, "reason" TEXT, "updatedAt" REAL)');
  db.exec('CREATE TABLE "taskKeys" ("taskId" TEXT, "key" TEXT, PRIMARY KEY ("taskId", "key"))');
  for (const id of EVERY) db.prepare('INSERT INTO "taskDisplay" VALUES (?, ?, ?, ?, 1, ?, ?, NULL, 1)').run(id, 'd', 'a', 'r', 'ready', '{}');
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The tasks out of *asked* whose document a viewer holding *keys* is given; no keys is a client's own evaluation. */
async function opened(delegate: QueryDelegate, keys?: string[], asked = EVERY): Promise<string[]> {
  const given: string[] = [];
  for (const taskId of asked) {
    const row = await delegate.run(mustGetQuery(queries, 'tasks.display').fn({args: {taskId} as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
    if (row) given.push((row as any).taskId);
  }
  return given;
}

/** The stored keys are the whole grant: a document is given when its task holds one of the viewer's keys. */
test('a task document is given for a task holding one of the viewer\'s keys and for no other', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate, VIEWER), [OPEN, OWN, SHARED]);
  assert.deepEqual(await opened(delegate, [...VIEWER, `bench:${BENCHMARK}`]), [OPEN, OWN, SHARED, MEMBER]);
  assert.deepEqual(await opened(delegate, ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator']), [OPEN, OWN, SHARED, MEMBER, CLOSED]);
  assert.deepEqual(await opened(delegate, ['audience:public']), []);
});

/** A key the database removes closes the document at the next evaluation, and a key it adds opens one. */
test('a task document follows its task\'s key rows as they change', async () => {
  const {db, delegate} = replica();
  db.prepare('DELETE FROM "taskKeys" WHERE "taskId" = ? AND "key" = ?').run(SHARED, 'user:viewer');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(CLOSED, 'user:viewer');
  db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(UNKEYED, 'audience:signed_in');
  assert.deepEqual(await opened(delegate, VIEWER), [OPEN, OWN, CLOSED, UNKEYED]);
});

/** A held key opens no document that is not ready or was prepared under another projector version. */
test('a held key gives no document that is unready or of another projector version', async () => {
  const {db, delegate} = replica();
  db.prepare('UPDATE "taskDisplay" SET "state" = ? WHERE "taskId" = ?').run('pending', OPEN);
  db.prepare('UPDATE "taskDisplay" SET "projectorVersion" = 2 WHERE "taskId" = ?').run(OWN);
  assert.deepEqual(await opened(delegate, VIEWER), [SHARED]);
});

/** The client holds no keys, so its own evaluation must not drop a document the server already synced. */
test('a client evaluating a task document without keys keeps every synced row', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate), EVERY);
});

test('ranked MCP names follow requested task access and disappear with a revoked share', /** Exercise the signed-in query. */ async () => {
  const {db, delegate} = replica();
  db.exec(`CREATE TABLE searchTasks (taskId TEXT PRIMARY KEY, digest TEXT, name TEXT, title TEXT, appSlugs TEXT, difficulty TEXT);
    CREATE TABLE taskSearchMcps (taskId TEXT PRIMARY KEY, digest TEXT, names TEXT);
    CREATE TABLE taskSearchMetrics (taskId TEXT, digest TEXT, audience TEXT, source TEXT, modelCount INTEGER,
      strongestScore REAL, weakestScore REAL, meanScore REAL, difficultyBand TEXT, typicalRuntimeSec REAL, PRIMARY KEY (taskId, audience))`);
  const digest = 'sha256:' + 'a'.repeat(64);
  for (const id of [OPEN, OWN, SHARED, CLOSED]) {
    db.prepare('INSERT INTO searchTasks VALUES (?, ?, ?, ?, ?, NULL)').run(id, digest, id, id, '[]');
    if (id !== OPEN) db.prepare('INSERT INTO taskSearchMcps VALUES (?, ?, ?)').run(id, digest, JSON.stringify([id]));
  }
  /** Leave OWN out of the requested IDs and ask for CLOSED without a key. */
  async function ranked(keys: string[]) {
    const query = queries.search.tasks.fn({args: {ids: [OPEN, SHARED, CLOSED]}, ctx: {userId: 'viewer', keys}});
    const rows = await delegate.run(query);
    return rows.map(/** Compare returned names by task. */ row => [row.taskId, row.mcps?.names]);
  }
  assert.deepEqual(await ranked(VIEWER), [[OPEN, undefined], [SHARED, [SHARED]]]);
  assert.deepEqual(await ranked(['user:viewer']), []);
  db.prepare('DELETE FROM taskKeys WHERE taskId = ? AND key = ?').run(SHARED, 'user:viewer');
  assert.deepEqual(await ranked(VIEWER), [[OPEN, undefined]]);
});
