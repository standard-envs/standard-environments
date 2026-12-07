import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery, type AST} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';

const DATASET = '58000000-0000-4000-8000-000000000008';
const OPEN = '00000000-0000-4000-8000-000000000011';
const PRIVATE = '00000000-0000-4000-8000-000000000012';
const CLOSED = '00000000-0000-4000-8000-000000000013';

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

test('a private member and a member whose key the viewer lacks are both left out of the count', async () => {
  const keys = ['audience:signed_in'];
  const tables = {task_keys: [
    {task_id: OPEN, key: 'audience:signed_in'},
    {task_id: PRIVATE, key: 'audience:signed_in'},
    {task_id: CLOSED, key: 'user:facet-hidden'},
  ]};
  const member = (taskId: string, visibility: string): MockRow => ({dataset_id: DATASET, task_id: taskId, visibility});
  for (const field of ['domain', 'category'] as const) {
    const ast = await facetAST(field, {userId: 'dev-contributor', keys});
    assert.deepEqual(ast.groupBy, [field]);
    assert.equal(ast.aggregate?.fn, 'count');
    assert.equal(counted(member(OPEN, 'benchmark'), ast.where, tables), true);
    assert.equal(counted(member(PRIVATE, 'private'), ast.where, tables), false);
    assert.equal(counted(member(CLOSED, 'benchmark'), ast.where, tables), false);
  }
});
