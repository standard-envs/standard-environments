import assert from 'node:assert/strict';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {mustGetQuery, type AST, type ReadonlyJSONObject} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';
import {publicationDocument} from '../src/publication.ts';

const ID = '00000000-0000-4000-8000-000000000001';
const pages = [
  ['canonicalBenchmarks.tasks', {datasetId: ID}],
  ['customBenchmarks.members', {benchmarkId: ID}],
  ['customBenchmarks.memberForkFacts', {benchmarkId: ID, taskIds: [ID]}],
] as const;

/** Transform the real named query with a mocked viewer context, without a database. */
async function queryAST(name: string, args: ReadonlyJSONObject, ctx: SyncContext): Promise<AST> {
  const result = await handleQueryRequest({schema, userID: ctx.userId || null, query: new URLSearchParams(),
    body: ['transform', [{id: 'member-page', name, args: [args]}]],
    handler: (query, input) => mustGetQuery(queries, query).fn({args: input, ctx})});
  assert.ok(!Array.isArray(result) && result.kind === 'QueryResponse' && 'queries' in result);
  const transformed = result.queries[0];
  assert.ok('ast' in transformed);
  return transformed.ast;
}

/** Require a relation joined solely through the member's task id. */
function taskRelation(parent: AST, table: string): AST {
  const relation = parent.related?.find(rel => rel.subquery.table === table);
  assert.ok(relation, `${parent.table} must attach ${table}`);
  assert.deepEqual(relation.correlation, {parentField: ['task_id'], childField: ['task_id']});
  return relation.subquery;
}

/** An exact equality, with no alternate condition that might authorize more rows. */
const equals = (column: string, value: boolean | string) =>
  ({type: 'simple', op: '=', left: {type: 'column', name: column}, right: {type: 'literal', value}});

/** Each nonnull origin id must independently resolve to one of the held task keys. */
function requireTaskKeyGate(origins: AST, column: string, keys: string[]): void {
  assert.equal(origins.where?.type, 'and');
  if (origins.where?.type !== 'and') assert.fail('expected conjunction');
  const isNull = {type: 'simple', op: 'IS', left: {type: 'column', name: column}, right: {type: 'literal', value: null}};
  const gate = origins.where.conditions.find(condition => condition.type === 'or'
    && condition.conditions.some(branch => isDeepStrictEqual(branch, isNull)));
  assert.ok(gate?.type === 'or');
  assert.equal(gate.conditions.length, 2);
  const exists = gate.conditions.find(condition => condition.type === 'correlatedSubquery');
  assert.ok(exists?.type === 'correlatedSubquery');
  assert.equal(exists.op, 'EXISTS');
  assert.deepEqual(exists.related.correlation, {parentField: [column], childField: ['task_id']});
  assert.equal(exists.related.subquery.table, 'task_keys');
  assert.deepEqual(exists.related.subquery.where, {type: 'simple', op: 'IN', left: {type: 'column', name: 'key'}, right: {type: 'literal', value: keys}});
}

test('both member pages attach ready facts, with only the current viewer’s origin including an explicit null', async () => {
  for (const [name, args] of pages) {
    for (const userId of ['alice', 'bob']) {
      const keys = ['audience:evidence', 'bench:shared', 'bench:owned', 'bench_owner:owned'];
      const facts = taskRelation(await queryAST(name, args, {userId, keys}), 'benchmark_member_fork_facts');
      assert.deepEqual(facts.where, equals('ready', true));
      const origins = taskRelation(facts, 'benchmark_member_fork_origins');
      // A nullable origin is the viewer's explicit hidden result, not a missing projection.
      assert.equal(origins.where?.type, 'and');
      if (origins.where?.type !== 'and') assert.fail('expected conjunction');
      assert.equal(origins.where.conditions.length, 3);
      assert.ok(origins.where.conditions.some(condition => isDeepStrictEqual(condition, equals('viewer_id', userId))));
      for (const id of ['origin_task_id', 'latest_task_id']) requireTaskKeyGate(origins, id, ['audience:evidence', 'bench:shared', 'bench_owner:owned']);
    }
  }
});

test('server context without a viewer fails closed; local evaluation retains synced origins', async () => {
  for (const [name, args] of pages) {
    const missing = taskRelation(await queryAST(name, args, {userId: '', keys: []}), 'benchmark_member_fork_facts');
    assert.deepEqual(taskRelation(missing, 'benchmark_member_fork_origins').where, {type: 'or', conditions: []});
    const local = taskRelation(await queryAST(name, args, {userId: 'alice'}), 'benchmark_member_fork_facts');
    assert.deepEqual(local.where, equals('ready', true));
    assert.equal(taskRelation(local, 'benchmark_member_fork_origins').where, undefined);
  }
});

type MockRow = Record<string, unknown>;

/** Evaluate the transformed predicates against mocked rows, failing on any unhandled AST operator. */
function matches(row: MockRow, where: AST['where'], tables: Record<string, MockRow[]>): boolean {
  if (!where) return true;
  switch (where.type) {
    case 'and': return where.conditions.every(condition => matches(row, condition, tables));
    case 'or': return where.conditions.some(condition => matches(row, condition, tables));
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
        row[column] === child[correlation.childField[index]]) && matches(child, subquery.where, tables));
    }
    default: return assert.fail('unexpected predicate');
  }
}

test('revoking the origin or latest share hides a stale ready origin before the postcommit worker drains', async () => {
  const originId = '00000000-0000-4000-8000-000000000002';
  const latestId = '00000000-0000-4000-8000-000000000003';
  const fact = {task_id: ID, ready: true, source_benchmark: null};
  const origin = {task_id: ID, viewer_id: 'alice', origin_task_id: originId, latest_task_id: latestId,
    origin: {version: 1, latest_version: 2, can_update: false}};
  const originShare = {task_id: originId, key: 'user:alice'};
  const latestShare = {task_id: latestId, key: 'bench:shared'};
  const held = ['audience:signed_in', 'user:alice', 'bench:shared'];
  for (const [name, args] of pages) {
    const facts = taskRelation(await queryAST(name, args, {userId: 'alice', keys: held}), 'benchmark_member_fork_facts');
    const origins = taskRelation(facts, 'benchmark_member_fork_origins');
    // No rebuild: these exact projected rows remain ready, and the same account still opens the member.
    assert.equal(matches(fact, facts.where, {}), true);
    assert.equal(matches(origin, origins.where, {task_keys: [originShare, latestShare]}), true);
    // A task share deletion removes the held task-key row, although Alice keeps her account key.
    assert.equal(matches(origin, origins.where, {task_keys: [latestShare]}), false);
    // A benchmark share deletion removes Alice's permission key, though the latest task stays a member.
    const revokedFacts = taskRelation(await queryAST(name, args, {userId: 'alice', keys: held.filter(key => key !== 'bench:shared')}),
      'benchmark_member_fork_facts');
    assert.equal(matches(fact, revokedFacts.where, {}), true);
    const revokedOrigins = taskRelation(revokedFacts, 'benchmark_member_fork_origins');
    assert.equal(matches(origin, revokedOrigins.where, {task_keys: [originShare, latestShare]}), false);
  }
});

test('fork facts publish only approved columns, with nullable origin and one shared row per task', () => {
  const columns = /** Published columns of a named table. */ (name: string) => publicationDocument().tables.find(entry => entry.table === name)?.columns;
  assert.deepEqual(columns('benchmark_member_fork_facts'), ['ready', 'source_benchmark', 'task_id']);
  assert.deepEqual(columns('benchmark_member_fork_origins'), ['latest_task_id', 'origin', 'origin_task_id', 'task_id', 'viewer_id']);
  const {benchmarkMemberForkFacts: facts, benchmarkMemberForkOrigins: origins} = schema.tables;
  assert.equal(facts.columns.sourceBenchmark.optional, true);
  assert.deepEqual(facts.primaryKey, ['taskId']);
  for (const column of ['origin', 'originTaskId', 'latestTaskId'] as const) assert.equal(origins.columns[column].optional, true);
  assert.deepEqual(origins.primaryKey, ['taskId', 'viewerId']);
  for (const member of ['canonicalDatasetTaskMembers', 'customBenchmarkTaskMembers'] as const) {
    assert.equal(schema.relationships[member].forkFacts[0].cardinality, 'one');
  }
  assert.equal(schema.relationships.benchmarkMemberForkFacts.viewerOrigins[0].cardinality, 'many');
});

test('customBenchmarks.members omits benchmark_member_fork_facts when forkFacts is false and keeps it by default', async () => {
  const ctx = {userId: 'alice', keys: ['audience:signed_in', `bench:${ID}`]};
  const withDefault = await queryAST('customBenchmarks.members', {benchmarkId: ID}, ctx);
  assert.ok(withDefault.related?.some(rel => rel.subquery.table === 'benchmark_member_fork_facts'));
  const withTrue = await queryAST('customBenchmarks.members', {benchmarkId: ID, forkFacts: true}, ctx);
  assert.ok(withTrue.related?.some(rel => rel.subquery.table === 'benchmark_member_fork_facts'));
  const withoutFacts = await queryAST('customBenchmarks.members', {benchmarkId: ID, forkFacts: false}, ctx);
  assert.equal(withoutFacts.related?.some(rel => rel.subquery.table === 'benchmark_member_fork_facts'), false);
});
