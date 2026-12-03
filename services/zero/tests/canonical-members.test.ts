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

const DATASET = '11111111-1111-4111-8111-111111111111';

/** Two members, one other dataset's member and both documents, keyed to signed-in. */
function replica(): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "canonicalDatasetTaskMembers" ("datasetId" TEXT, "ordinal" INTEGER, "taskId" TEXT, "taskDigest" TEXT, "org" TEXT, "name" TEXT, "title" TEXT, "domain" TEXT, "category" TEXT, "difficulty" TEXT, "tags" TEXT, "appSlugs" TEXT, "primaryDomainKey" TEXT, "primaryCapabilityKey" TEXT, "visibility" TEXT, "provenance" TEXT, "state" TEXT, "version" INTEGER, "digest" TEXT, "forkedFromDigest" TEXT, "createdAt" REAL, "searchText" TEXT, PRIMARY KEY ("datasetId", "ordinal"))');
  db.exec('CREATE TABLE "taskKeys" ("taskId" TEXT, "key" TEXT, PRIMARY KEY ("taskId", "key"))');
  db.exec('CREATE TABLE "taskDisplay" ("taskId" TEXT PRIMARY KEY, "sourceDigest" TEXT, "archiveDigest" TEXT, "sourceRevision" TEXT, "projectorVersion" INTEGER, "state" TEXT, "document" TEXT, "reason" TEXT, "updatedAt" REAL)');
  /** One member row whose search text is its name, title and tag. */
  const member = (dataset: string, ordinal: number, task: string, title: string, domain: string, category: string, name: string) => db.exec(`INSERT INTO "canonicalDatasetTaskMembers" VALUES ('${dataset}', ${ordinal}, '${task}', 'sha256:${ordinal}', 'org', '${name}', '${title}', '${domain}', '${category}', NULL, '["tag"]', '[]', 'domain', 'capability', 'benchmark', 'benchmark_reference', 'accepted', 1, 'sha256:${ordinal}', NULL, 1.0, '${name} ${title} tag')`);
  member(DATASET, 0, 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'Opening balance', 'finance', 'analysis', 'one');
  member(DATASET, 1, 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'Payment flow', 'commerce', 'commerce', 'two');
  member(DATASET, 2, 'cccccccc-cccc-4ccc-8ccc-cccccccccccc', 'Unreadable', 'commerce', 'analysis', 'three');
  member('22222222-2222-4222-8222-222222222222', 0, 'dddddddd-dddd-4ddd-8ddd-dddddddddddd', 'Other dataset', 'finance', 'analysis', 'other');
  db.exec(`INSERT INTO "taskKeys" VALUES ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'audience:signed_in'), ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'audience:signed_in'), ('dddddddd-dddd-4ddd-8ddd-dddddddddddd', 'audience:signed_in')`);
  db.exec(`INSERT INTO "taskDisplay" VALUES ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'sha256:0', 'sha256:0', 'r', 1, 'ready', '{"instruction":"run"}', NULL, 1.0)`);
  return new QueryDelegate(silent, db, schema);
}

/** One member page for a signed-in viewer. */
async function page(delegate: QueryDelegate, args: Record<string, unknown>): Promise<any> {
  return delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.tasks').fn({
    args: {datasetId: DATASET, limit: 2, ...args}, ctx: {userId: 'alice', keys: ['audience:signed_in']},
  } as any) as any) as any;
}

test('a canonical member page is keyset-ordered and carries the visible document', /** The member and its task document arrive together. */ async () => {
  const delegate = replica();
  const first = await page(delegate, {});
  assert.deepEqual([...first].map(/** The ordinal order. */ (row: any) => row.ordinal), [0, 1]);
  assert.deepEqual(first[0].document.document, {instruction: 'run'});

  const second = await page(delegate, {after: 0});
  assert.deepEqual([...second].map(/** The rows after the cursor. */ (row: any) => row.ordinal), [1]);
});

test('search, domain and category filter in the query', /** The server-side filters do not need the whole membership. */ async () => {
  const delegate = replica();
  assert.deepEqual([...(await page(delegate, {q: 'payment', after: 0}))].map(/** The matching row. */ (row: any) => row.ordinal), [1]);
  assert.deepEqual([...(await page(delegate, {q: 'opening balance'}))].map(/** Both words must match. */ (row: any) => row.ordinal), [0]);
  assert.deepEqual([...(await page(delegate, {q: 'opening payment'}))].map(/** No row holds both. */ (row: any) => row.ordinal), []);
  assert.deepEqual([...(await page(delegate, {domain: 'commerce'}))].map(/** The matching row. */ (row: any) => row.ordinal), [1]);
  assert.deepEqual([...(await page(delegate, {category: 'commerce'}))].map(/** The matching row. */ (row: any) => row.ordinal), [1]);
  assert.deepEqual([...(await page(delegate, {category: 'analysis'}))].map(/** The matching row. */ (row: any) => row.ordinal), [0]);
  assert.deepEqual([...(await page(delegate, {category: 'analysis', q: 'unread'}))].map(/** The matching row. */ (row: any) => row.ordinal), []);
});

test('a task without the viewer’s key is absent, and the count excludes it', /** Task keys gate the member and its document alike. */ async () => {
  const delegate = replica();
  const rows = [...(await page(delegate, {}))];
  assert.ok(rows.every(/** No unreadable member. */ (row: any) => row.taskId !== 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'));
  const total = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskCount').fn({
    args: {datasetId: DATASET}, ctx: {userId: 'alice', keys: ['audience:signed_in']},
  } as any) as any);
  assert.equal(total, 2);
});
