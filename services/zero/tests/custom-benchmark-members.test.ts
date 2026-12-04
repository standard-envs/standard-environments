import assert from 'node:assert/strict';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import type {Access} from '../src/handler.ts';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {SECRET, TOKEN, handleRequest} from './access.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const BENCH = 'abcdef00-0000-4000-8000-000000000100';
const CLOSED_BENCH = 'abcdef00-0000-4000-8000-000000000101';
const OPEN_TASK = 'abcdef00-0000-4000-8000-000000000111';
const SHARED_TASK = 'abcdef00-0000-4000-8000-000000000112';
const HIDDEN_TASK = 'abcdef00-0000-4000-8000-000000000113';
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', `bench:${BENCH}`];

// Zero query tests evaluate ZQL in-memory via zqlite `:memory:` (matching existing
// `services/zero/tests/` suites); Tests rule 5 forbids Postgres `ge_test_*` fixtures.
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

type Predicate = {type: string; conditions?: Predicate[]; op?: string;
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: QueryAST};
  left?: {type: string; name: string}; right?: {type: string; value: unknown}};
type QueryAST = {table: string; where?: Predicate; limit?: number; related?: {subquery: QueryAST}[]};

/** Keep only effective conjuncts of a Zero AST predicate. */
function conjuncts(condition?: Predicate): Predicate[] {
  return condition?.type === 'and' ? condition.conditions!.flatMap(conjuncts) : condition ? [condition] : [];
}

/** Require an exact scalar guard directly in this query's conjunction. */
function requireScalar(ast: QueryAST, column: string, op: string, value: unknown): void {
  assert.ok(conjuncts(ast.where).some(condition => isDeepStrictEqual(condition,
    {type: 'simple', op, left: {type: 'column', name: column}, right: {type: 'literal', value}})),
  `${ast.table} must constrain ${column} ${op} ${JSON.stringify(value)}`);
}

/** Require a conjunctive EXISTS joined through the exact key columns. */
function requireExists(ast: QueryAST, table: string, parent: string[], child: string[]): QueryAST {
  const predicate = conjuncts(ast.where).find(condition => condition.type === 'correlatedSubquery'
    && condition.op === 'EXISTS' && condition.related?.subquery.table === table);
  assert.ok(predicate?.related, `${ast.table} must require EXISTS ${table}`);
  assert.deepEqual(predicate.related.correlation, {parentField: parent, childField: child});
  return predicate.related.subquery;
}

/** Build a Zero transform wire request for *name* and *args*. */
function transformRequest(name: string, args: unknown): Request {
  return new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])});
}

/** Custom member pages, counts, and visible-page documents are keyset, dual-keyed, and refuse malformed arguments. */
test('custom benchmark member queries are keyset, dual-keyed, and refuse malformed arguments', async () => {
  const unread: Access = {secret: SECRET, held: async () => {throw new Error('the stored list must not be read');}};
  const response = await handleRequest(transformRequest('customBenchmarks.members', {benchmarkId: BENCH, after: 4, limit: 10}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'custom_benchmark_task_members');
  requireScalar(ast, 'benchmark_id', '=', BENCH);
  requireScalar(ast, 'ordinal', '>', 4);
  assert.equal(ast.limit, 11);
  requireExists(ast, 'custom_benchmark_keys', ['benchmark_id'], ['benchmark_id']);
  requireExists(ast, 'task_keys', ['task_id'], ['task_id']);

  const count = await handleRequest(transformRequest('customBenchmarks.memberCount', {benchmarkId: BENCH, after: 4, limit: 10}));
  assert.equal(count.status, 200);
  const countAst: QueryAST = (await count.json()).queries[0].ast;
  assert.equal(countAst.table, 'custom_benchmark_task_members');
  assert.equal(conjuncts(countAst.where).some(condition => condition.left?.name === 'ordinal'), false);
  requireExists(countAst, 'custom_benchmark_keys', ['benchmark_id'], ['benchmark_id']);
  requireExists(countAst, 'task_keys', ['task_id'], ['task_id']);

  const docs = await handleRequest(transformRequest('customBenchmarks.memberDocuments', {benchmarkId: BENCH, taskIds: [OPEN_TASK]}));
  assert.equal(docs.status, 200);
  const docsAst: QueryAST = (await docs.json()).queries[0].ast;
  assert.equal(docsAst.table, 'custom_benchmark_task_members');
  requireScalar(docsAst, 'benchmark_id', '=', BENCH);
  requireScalar(docsAst, 'task_id', 'IN', [OPEN_TASK]);
  requireExists(docsAst, 'custom_benchmark_keys', ['benchmark_id'], ['benchmark_id']);
  requireExists(docsAst, 'task_keys', ['task_id'], ['task_id']);
  const docSub = docsAst.related?.find(rel => rel.subquery.table === 'task_display_projections')?.subquery;
  assert.ok(docSub);
  requireScalar(docSub, 'state', '=', 'ready');
  requireScalar(docSub, 'projector_version', '=', 1);

  for (const [name, args] of [
    ['customBenchmarks.members', {benchmarkId: 'bad'}],
    ['customBenchmarks.members', {benchmarkId: BENCH, limit: 0}],
    ['customBenchmarks.members', {benchmarkId: BENCH, limit: 501}],
    ['customBenchmarks.members', {benchmarkId: BENCH, after: -1}],
    ['customBenchmarks.members', {benchmarkId: BENCH, extra: true}],
    ['customBenchmarks.memberDocuments', {benchmarkId: BENCH, taskIds: []}],
    ['customBenchmarks.memberDocuments', {benchmarkId: BENCH, taskIds: ['not-a-uuid']}],
  ] as const) {
    const bad = await handleRequest(transformRequest(name, args), unread);
    assert.equal(bad.status, 400, `${name} ${JSON.stringify(args)}`);
  }
});
