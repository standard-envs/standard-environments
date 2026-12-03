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
/** A campaign the rule serves, one it does not (no key row), and one whose key no account holds. */
const OPEN = 'abcdef00-0000-4000-8000-000000000021';
const CLOSED = 'abcdef00-0000-4000-8000-000000000022';
const OTHER = 'abcdef00-0000-4000-8000-000000000023';
/** Each campaign's stored keys: `campaign_keys.py` writes the signed-in key alone, so the third is not a row it writes. */
const HELD: Record<string, string[]> = {[OPEN]: ['audience:signed_in'], [OTHER]: ['user:stranger']};
const EVERY = [OPEN, CLOSED, OTHER];
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];

/** An in-memory replica of the campaign, tile and key tables under the schema's own names: every campaign has two tiles. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "campaigns" ("campaignId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "status" TEXT, "setup" TEXT, "configDigest" TEXT, "starterMayEnd" INTEGER, "harness" TEXT, "harnessVersion" TEXT, "provider" TEXT, "model" TEXT, "reasoningEffort" TEXT, "taskTotal" REAL, "finishedCount" REAL, "runningCount" REAL, "claimedCount" REAL, "contributorCount" REAL, "scoreSoFar" REAL, "publishError" TEXT, "createdAt" REAL, "firedAt" REAL, "completedAt" REAL, "endedAt" REAL, "publishedAt" REAL, "updatedAt" REAL)');
  db.exec('CREATE TABLE "campaignTasks" ("campaignId" TEXT, "taskId" TEXT, "ordinal" REAL, "taskName" TEXT, "state" TEXT, "contributorRef" TEXT, "contributorLabel" TEXT, "jobId" TEXT, "trialId" TEXT, "reward" REAL, "returnCount" REAL, "lastFailure" TEXT, "finishedAt" REAL, "updatedAt" REAL, PRIMARY KEY ("campaignId", "taskId"))');
  db.exec('CREATE TABLE "campaignComparisons" ("campaignId" TEXT PRIMARY KEY, "payload" JSON)');
  db.exec('CREATE TABLE "campaignKeys" ("campaignId" TEXT, "key" TEXT, PRIMARY KEY ("campaignId", "key"))');
  db.exec('CREATE TABLE "datasets" ("datasetId" TEXT PRIMARY KEY, "name" TEXT, "org" TEXT, "taskCount" INTEGER, "description" TEXT)');
  db.exec('CREATE TABLE "customBenchmarks" ("benchmarkId" TEXT PRIMARY KEY, "ownerId" TEXT, "name" TEXT, "description" TEXT, "visibility" TEXT, "publishedAt" REAL, "domainKeys" TEXT, "capabilityKeys" TEXT, "environmentKeys" TEXT, "taxonomyVersion" TEXT, "tags" TEXT, "approvedTaskCount" INTEGER, "hasPrompts" INTEGER, "deletionStartedAt" REAL, "archivedAt" REAL, "updatedAt" REAL, "createdAt" REAL)');
  db.exec('CREATE TABLE "campaignViewers" ("campaignId" TEXT, "userId" TEXT, "contributorRef" TEXT, "groupIds" TEXT, "isStarter" INTEGER, PRIMARY KEY ("campaignId", "userId"))');
  for (const id of EVERY) {
    db.prepare('INSERT INTO "campaigns" ("campaignId", "status", "harness", "harnessVersion", "provider", "model", "taskTotal", "finishedCount", "runningCount", "claimedCount", "contributorCount", "createdAt", "updatedAt") VALUES (?, ?, ?, ?, ?, ?, 2, 0, 0, 0, 0, 1, 1)').run(id, 'open', 'codex', '1', 'openai', 'm');
    db.prepare('INSERT INTO "campaignComparisons" VALUES (?, ?)').run(id, '{"rows":[],"outside_trials":4}');
    for (const ordinal of [1, 0]) db.prepare('INSERT INTO "campaignTasks" ("campaignId", "taskId", "ordinal", "taskName", "state", "returnCount", "updatedAt") VALUES (?, ?, ?, ?, ?, 0, 1)').run(id, `task-${ordinal}`, ordinal, 'org/task', 'open');
  }
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "campaignKeys" VALUES (?, ?)').run(id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The context a viewer holding *keys* asks with; no keys is a client's own evaluation. */
const asking = (keys?: string[]): any => ({userId: 'viewer', ...(keys ? {keys} : {})});

/** What each campaign query gives a viewer holding *keys*: the campaigns by id, the listed ones, visible comparisons, and tile ordinals. */
async function given(delegate: QueryDelegate, keys?: string[]): Promise<{got: string[]; listed: string[]; tiles: Record<string, number[]>; comparisons: string[]}> {
  const got: string[] = [];
  const tiles: Record<string, number[]> = {};
  const comparisons: string[] = [];
  for (const campaignId of EVERY) {
    const row = await delegate.run(mustGetQuery(queries, 'campaigns.get').fn({args: {campaignId} as any, ctx: asking(keys)}) as any);
    if (row) got.push((row as any).campaignId);
    const compared = await delegate.run(mustGetQuery(queries, 'campaigns.comparison').fn({args: {campaignId} as any, ctx: asking(keys)}) as any);
    if ((compared as unknown[]).length) comparisons.push(campaignId);
    const cells = await delegate.run(mustGetQuery(queries, 'campaigns.tasks').fn({args: {campaignId} as any, ctx: asking(keys)}) as any);
    tiles[campaignId] = (cells as unknown as {ordinal: number}[]).map(/** The tile's place on the board. */ cell => cell.ordinal);
  }
  const rows = await delegate.run(mustGetQuery(queries, 'campaigns.viewport').fn({args: {campaignIds: EVERY} as any, ctx: asking(keys)}) as any);
  return {got, listed: (rows as unknown as {campaignId: string}[]).map(/** The card's campaign. */ row => row.campaignId).sort(), tiles, comparisons};
}

/** The stored key is the whole grant: a campaign, its card and its tiles are given when it holds one of the viewer's keys. */
test('a campaign, its card and its tiles are given for a campaign holding one of the viewer\'s keys and for no other', async () => {
  const {delegate} = replica();
  assert.deepEqual(await given(delegate, VIEWER), {got: [OPEN], listed: [OPEN], comparisons: [OPEN], tiles: {[OPEN]: [0, 1], [CLOSED]: [], [OTHER]: []}});
  assert.deepEqual(await given(delegate, ['audience:public']), {got: [], listed: [], comparisons: [], tiles: {[OPEN]: [], [CLOSED]: [], [OTHER]: []}});
});

/** A key the database removes closes the board at the next evaluation, and a key it adds opens one. */
test('a campaign follows its key row as it changes', async () => {
  const {db, delegate} = replica();
  db.prepare('DELETE FROM "campaignKeys" WHERE "campaignId" = ?').run(OPEN);
  db.prepare('INSERT INTO "campaignKeys" VALUES (?, ?)').run(CLOSED, 'audience:signed_in');
  assert.deepEqual(await given(delegate, VIEWER), {got: [CLOSED], listed: [CLOSED], comparisons: [CLOSED], tiles: {[OPEN]: [], [CLOSED]: [0, 1], [OTHER]: []}});
});

/** A saved standings row withdraws when the viewer loses the campaign's key. */
test('a revoked campaign key withdraws its stored comparison', async () => {
  const {db, delegate} = replica();
  const comparison = mustGetQuery(queries, 'campaigns.comparison').fn({args: {campaignId: OPEN} as any, ctx: asking(VIEWER)}) as any;
  assert.equal((await delegate.run(comparison) as unknown[]).length, 1);
  db.prepare('DELETE FROM "campaignKeys" WHERE "campaignId" = ?').run(OPEN);
  assert.deepEqual(await delegate.run(comparison), []);
});

/** The client holds no keys, so its own evaluation must not drop a board the server already synced. */
test('a client evaluating a campaign query without keys keeps every synced row', async () => {
  const {delegate} = replica();
  assert.deepEqual(await given(delegate), {got: EVERY, listed: EVERY, comparisons: EVERY, tiles: {[OPEN]: [0, 1], [CLOSED]: [0, 1], [OTHER]: [0, 1]}});
});
