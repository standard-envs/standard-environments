import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery, type AST} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {KEYED_QUERIES, queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});

const DATASET = '58000000-0000-4000-8000-000000000008';
const OPEN = '00000000-0000-4000-8000-000000000011';
const PRIVATE = '00000000-0000-4000-8000-000000000012';

type MockRow = Record<string, unknown>;

/** Transform taskFacets for one viewer, without a database. */
async function facetAST(field: 'domain' | 'category', ctx: SyncContext): Promise<AST> {
  const result = await handleQueryRequest({schema, userID: ctx.userId || null, query: new URLSearchParams(),
    body: ['transform', [{id: 'task-facets', name: 'canonicalBenchmarks.taskFacets', args: [{datasetId: DATASET, field}]}]],
    handler: (query, input) => mustGetQuery(queries, query).fn({args: input, ctx})});
  assert.ok(!Array.isArray(result) && result.kind === 'QueryResponse' && 'queries' in result);
  const transformed = result.queries[0];
  assert.ok('ast' in transformed);
  return transformed.ast;
}

/** Whether one mocked member is in the grouped count. An unhandled operator fails the test. */
function counted(row: MockRow, where: AST['where'], tables: Record<string, MockRow[]>): boolean {
  if (!where) return true;
  switch (where.type) {
    case 'and': return where.conditions.every(condition => counted(row, condition, tables));
    case 'or': return where.conditions.some(condition => counted(row, condition, tables));
    case 'simple': {
      assert.equal(where.left.type, 'column');
      assert.equal(where.right.type, 'literal');
      if (where.left.type !== 'column' || where.right.type !== 'literal') assert.fail('expected scalar comparison');
      const value = row[where.left.name];
      if (where.op === '=' || where.op === 'IS') return value === where.right.value;
      if (where.op === 'IN' && Array.isArray(where.right.value)) return where.right.value.includes(value);
      return assert.fail(`unexpected operator ${where.op}`);
    }
    case 'correlatedSubquery': {
      assert.equal(where.op, 'EXISTS');
      const {correlation, subquery} = where.related;
      return tables[subquery.table].some(child => correlation.parentField.every((column, index) =>
        row[column] === child[correlation.childField[index]]) && counted(child, subquery.where, tables));
    }
    default: return assert.fail('unexpected predicate');
  }
}

test('a private member is left out of the count, and so is every member for a viewer without its key', async () => {
  const tables = {task_keys: [
    {task_id: OPEN, key: 'audience:signed_in'},
    {task_id: PRIVATE, key: 'user:dev-contributor'},
  ]};
  const member = (taskId: string, visibility: string): MockRow => ({dataset_id: DATASET, task_id: taskId, visibility});
  for (const field of ['domain', 'category'] as const) {
    const ast = await facetAST(field, {userId: 'dev-contributor', keys: ['audience:signed_in', 'user:dev-contributor']});
    assert.deepEqual(ast.groupBy, [field]);
    assert.equal(ast.aggregate?.fn, 'count');
    assert.equal(counted(member(OPEN, 'benchmark'), ast.where, tables), true);
    assert.equal(counted(member(PRIVATE, 'private'), ast.where, tables), false);
    const outside = await facetAST(field, {userId: 'outsider', keys: ['audience:public', 'user:outsider']});
    assert.equal(counted(member(OPEN, 'benchmark'), outside.where, tables), false);
  }
});

/** The tables an AST's `where` checks with EXISTS. */
function probed(where: AST['where']): string[] {
  if (!where) return [];
  if (where.type === 'and' || where.type === 'or') return where.conditions.flatMap(probed);
  return where.type === 'correlatedSubquery' ? [where.related.subquery.table] : [];
}

test('taskFacets checks task keys only for a viewer without the signed-in key', async () => {
  for (const field of ['domain', 'category'] as const) {
    assert.deepEqual(probed((await facetAST(field, {userId: 'dev-contributor', keys: ['audience:public', 'audience:signed_in']})).where), []);
    assert.deepEqual(probed((await facetAST(field, {userId: 'dev-contributor', keys: ['audience:public', 'user:dev-contributor']})).where), ['task_keys']);
  }
});

// Review note: CLAUDE.md Tests rule 5 forbids Postgres ge_test_* DBs;
// Zero tests use @rocicorp/zero/zqlite ':memory:' (like run-paging.test.ts) with no DB server.
/** The replica tables a canonical member page reads. */
function memberTables(db: Database): void {
  db.exec(`CREATE TABLE "canonicalDatasetTaskMembers" (
    "datasetId" TEXT, "ordinal" INTEGER, "taskId" TEXT, "taskDigest" TEXT, "org" TEXT, "name" TEXT, "title" TEXT,
    "domain" TEXT, "category" TEXT, "difficulty" TEXT, "tags" TEXT, "appSlugs" TEXT,
    "primaryDomainKey" TEXT, "primaryCapabilityKey" TEXT, "visibility" TEXT, "provenance" TEXT, "state" TEXT,
    "version" INTEGER, "digest" TEXT, "forkedFromDigest" TEXT, "createdAt" REAL, "searchText" TEXT,
    "signedInRunCount" INTEGER, "signedInGradedTrialCount" INTEGER, "runReadiness" TEXT,
    PRIMARY KEY ("datasetId", "ordinal"))`);
  db.exec('CREATE TABLE "taskKeys" ("taskId" TEXT, "key" TEXT, PRIMARY KEY ("taskId", "key"))');
  db.exec('CREATE TABLE "canonicalTaskViewerCounts" ("key" TEXT, "taskOrg" TEXT, "taskName" TEXT, "runCount" INTEGER, "gradedTrialCount" INTEGER, PRIMARY KEY ("key", "taskOrg", "taskName"))');
  db.exec('CREATE TABLE "benchmarkMemberForkFacts" ("taskId" TEXT PRIMARY KEY, "sourceBenchmark" TEXT, "ready" INTEGER)');
  db.exec('CREATE TABLE "benchmarkMemberForkOrigins" ("taskId" TEXT, "viewerId" TEXT, "origin" TEXT, "originTaskId" TEXT, "latestTaskId" TEXT, PRIMARY KEY ("taskId", "viewerId"))');
}

/** In-memory replica of canonical members, keys and task-row relations with the 73-vs-69 shape. */
function replica(): QueryDelegate {
  const db = new Database(silent, ':memory:');
  memberTables(db);
  const insertMember = db.prepare(`INSERT INTO "canonicalDatasetTaskMembers" VALUES (?, ?, ?, 'td', 'org', ?, ?, ?, ?, NULL, '[]', '[]', NULL, NULL, ?, 'benchmark_reference', 'accepted', 1, 'd', NULL, 1, ?, 0, 0, '{"runnable":true}')`);
  const insertKey = db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)');
  let ordinal = 1;
  /** Seed *count* canonical members under *domain*, *category*, *visibility* and *key*. */
  const add = (count: number, domain: string | null, category: string | null, visibility = 'benchmark', key = 'audience:signed_in') => {
    for (let i = 0; i < count; i += 1) {
      const taskId = `00000000-0000-4000-8000-${String(ordinal).padStart(12, '0')}`;
      const name = `task-${ordinal}`;
      insertMember.run(DATASET, ordinal, taskId, name, name, domain, category, visibility, name);
      insertKey.run(taskId, key);
      ordinal += 1;
    }
  };
  add(69, 'Law & Public Policy', 'Analysis & Reasoning');
  add(5, 'Law & Public Policy', 'Writing');
  add(5, 'Law & Public Policy', null);
  add(4, 'Finance & Accounting', 'Analysis & Reasoning');
  add(92, 'Finance & Accounting', 'Planning');
  add(65, 'Health', null);
  add(2, 'Law & Public Policy', 'Analysis & Reasoning', 'private', 'user:dev-contributor');
  add(3, 'Law & Public Policy', 'Analysis & Reasoning', 'private', 'user:other');
  return new QueryDelegate(silent, db, schema);
}

test('taskFacets narrows each filter option count by the other filter on an in-memory replica', async () => {
  const delegate = replica();
  const ctx: SyncContext = {userId: 'dev-contributor', keys: ['audience:signed_in']};
  const allCapabilities = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskFacets').fn({args: {datasetId: DATASET, field: 'category'} as any, ctx}) as any) as any[];
  assert.equal(allCapabilities.find(g => g.category === 'Analysis & Reasoning')?.count, 73);

  const narrowedCapabilities = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskFacets').fn({
    args: {datasetId: DATASET, field: 'category', domain: 'Law & Public Policy'} as any, ctx,
  }) as any) as any[];
  const listedRows = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.tasks').fn({
    args: {datasetId: DATASET, domain: 'Law & Public Policy', category: 'Analysis & Reasoning', limit: 500} as any, ctx,
  }) as any) as any[];
  assert.equal(listedRows.length, 69);
  assert.equal(narrowedCapabilities.find(g => g.category === 'Analysis & Reasoning')?.count, listedRows.length);
  assert.equal(narrowedCapabilities.reduce((sum, g) => sum + g.count, 0), 79);

  // Even when the viewer holds their own private task's key, taskFacets keeps benchmark-only counts.
  const withPrivateCtx: SyncContext = {userId: 'dev-contributor', keys: ['audience:signed_in', 'user:dev-contributor']};
  const withPrivate = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskFacets').fn({
    args: {datasetId: DATASET, field: 'category', domain: 'Law & Public Policy'} as any, ctx: withPrivateCtx,
  }) as any) as any[];
  assert.equal(withPrivate.find(g => g.category === 'Analysis & Reasoning')?.count, 69);

  const narrowedDomains = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskFacets').fn({
    args: {datasetId: DATASET, field: 'domain', category: 'Analysis & Reasoning'} as any, ctx,
  }) as any) as any[];
  assert.deepEqual(
    narrowedDomains.map(g => [g.domain, g.count]).sort((a, b) => String(a[0]).localeCompare(String(b[0]))),
    [['Finance & Accounting', 4], ['Law & Public Policy', 69]],
  );
});

test('the open and keyed counts split the whole count, for every viewer and filter', async () => {
  const delegate = replica();
  const law = {domain: 'Law & Public Policy'}, analysis = {category: 'Analysis & Reasoning'};
  const own = ['audience:signed_in', 'user:dev-contributor'];
  // The replica holds 240 benchmark members, 2 of the viewer's own private ones (241, 242) and 3 of another account's (243-245).
  const cases: [string[], Record<string, string>, number, number][] = [
    [own, {}, 240, 2], [own, law, 79, 2], [own, analysis, 73, 2], [own, {...law, ...analysis}, 69, 2],
    [own, {q: 'TASK 24'}, 4, 2], [own, {q: 'task 24', ...analysis}, 1, 2], [own, {domain: 'Health'}, 65, 0],
    [['audience:signed_in'], {}, 240, 0], [['audience:signed_in', 'user:other'], law, 79, 3],
    [['user:other'], {}, 0, 3], [['user:nobody'], {}, 0, 0],
  ];
  for (const [keys, filters, open, keyed] of cases) {
    /** The count of one part, or of every member when *part* is omitted. */
    const count = (part?: 'open' | 'keyed') => delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskCount')
      .fn({args: {datasetId: DATASET, ...filters, ...(part ? {part} : {})} as any, ctx: {userId: 'dev-contributor', keys}}) as any);
    assert.deepEqual([await count('open'), await count('keyed'), await count()], [open, keyed, open + keyed], JSON.stringify([keys, filters]));
  }
});

test('only the count takes a part', () => {
  assert.equal(KEYED_QUERIES['canonicalBenchmarks.taskCount'].safeParse({datasetId: DATASET, part: 'open'}).success, true);
  assert.equal(KEYED_QUERIES['canonicalBenchmarks.taskCount'].safeParse({datasetId: DATASET, part: 'private'}).success, false);
  assert.equal(KEYED_QUERIES['canonicalBenchmarks.tasks'].safeParse({datasetId: DATASET, part: 'open'}).success, false);
});

/** Members whose `searchText` holds what the database trigger stores: `catalog_search.search_tokens`' lowercase of name and title. */
test('canonical member search matches the pinned lowercase literally, and the count agrees', async () => {
  const db = new Database(silent, ':memory:');
  memberTables(db);
  const insertMember = db.prepare(`INSERT INTO "canonicalDatasetTaskMembers" VALUES (?, ?, ?, 'td', 'org', ?, ?, NULL, NULL, NULL, '[]', '[]', NULL, NULL, 'benchmark', 'benchmark_reference', 'accepted', 1, 'd', NULL, 1, ?, 0, 0, '{"runnable":true}')`);
  const stored: [string, string, string][] = [
    ['a7ce', 'x꟎', 'a7ce x꟎'],
    ['a7cf', 'x꟏', 'a7cf x꟏'],
    ['sigma', 'ΑΣ꟎', 'sigma ας꟎'],
    ['bom', '﻿dog', 'bom ﻿dog'],
    ['dog', 'Dog', 'dog dog'],
  ];
  stored.forEach(/** Store one member, open to every signed-in account. */ ([name, title, searchText], index) => {
    const taskId = `00000000-0000-4000-8000-${String(index + 1).padStart(12, '0')}`;
    insertMember.run(DATASET, index + 1, taskId, name, title, searchText);
    db.prepare('INSERT INTO "taskKeys" VALUES (?, ?)').run(taskId, 'audience:signed_in');
  });
  const delegate = new QueryDelegate(silent, db, schema);
  const ctx: SyncContext = {userId: 'dev-contributor', keys: ['audience:signed_in']};
  /** The member names a search for *q* lists, and its count. */
  const search = async (q: string) => {
    const args = {datasetId: DATASET, limit: 50, q} as any;
    const rows = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.tasks').fn({args, ctx}) as any) as any[];
    const count = await delegate.run(mustGetQuery(queries, 'canonicalBenchmarks.taskCount').fn({args, ctx}) as any);
    return {names: rows.map(/** The member's name. */ row => row.name), count};
  };
  assert.deepEqual(await search('꟎'), {names: ['a7ce', 'sigma'], count: 2});
  assert.deepEqual(await search('X꟏'), {names: ['a7cf'], count: 1});
  assert.deepEqual(await search('ΑΣ꟎'), {names: ['sigma'], count: 1});
  assert.deepEqual(await search('﻿DOG'), {names: ['bom'], count: 1});
  assert.deepEqual(await search('dog'), {names: ['bom', 'dog'], count: 2});
  assert.deepEqual(await search('\u0000\u0085\u001c'), {names: stored.map(/** The stored member's name. */ ([name]) => name), count: 5});
});
