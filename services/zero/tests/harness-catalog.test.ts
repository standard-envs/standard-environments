import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery, type AST} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import publication from '../publication.json' with {type: 'json'};

/** Transform the actual catalog query for this viewer's stored role. */
async function catalogAST(role: string): Promise<AST> {
  const result = await handleQueryRequest({schema, userID: 'alice', query: new URLSearchParams(),
    body: ['transform', [{id: 'harness-catalog', name: 'harnesses.catalog', args: [{}]}]],
    handler: /** Apply the registered query with the verified viewer context. */ (query, args) =>
      mustGetQuery(queries, query).fn({args, ctx: {userId: 'alice', role}})});
  assert.ok(!Array.isArray(result) && result.kind === 'QueryResponse' && 'queries' in result);
  const transformed = result.queries[0];
  assert.ok('ast' in transformed);
  return transformed.ast;
}

test('every signed-in role reads the whole catalog in REST order', /** REST answers any signed-in caller the same list. */ async () => {
  for (const role of ['admin', 'contributor', 'lab', '']) {
    const ast = await catalogAST(role);
    assert.equal(ast.table, 'harness_catalog');
    assert.equal(ast.where, undefined, role);
    assert.deepEqual(ast.orderBy?.[0], ['position', 'asc']);
  }
});

test('the row digest stays on the server', /** Only what the page shows is published. */ () => {
  const table = publication.tables.find((entry: {table: string}) => entry.table === 'harness_catalog');
  assert.deepEqual(table?.columns, ['adapter_unavailable', 'id', 'item', 'original_unavailable', 'position']);
});
