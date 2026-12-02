import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery, type AST} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** Transform the actual named Vault query with this authenticated viewer. */
async function queryAST(name: 'vault.credentials' | 'vault.options' | 'vault.endpoints', userId: string): Promise<AST> {
  const result = await handleQueryRequest({schema, userID: userId, query: new URLSearchParams(),
    body: ['transform', [{id: 'vault-read', name, args: [{}]}]],
    handler: /** Apply the registered query with the verified viewer context. */ (query, args) =>
      mustGetQuery(queries, query).fn({args, ctx: {userId}})});
  assert.ok(!Array.isArray(result));
  assert.equal(result.kind, 'QueryResponse');
  assert.ok('queries' in result);
  assert.equal(result.userID, userId);
  assert.equal(result.queries.length, 1);
  const transformed = result.queries[0];
  assert.ok('ast' in transformed);
  return transformed.ast;
}

test('vault credentials require the viewer and live-row filters with stable newest-first order', /** Pin owner scope, revocation and ordering in transformed ZQL. */ async () => {
  for (const userId of ['alice', 'bob']) {
    const ast = await queryAST('vault.credentials', userId);
    assert.equal(ast.table, 'user_credentials');
    assert.deepEqual(ast.where, {type: 'and', conditions: [
      {type: 'simple', op: 'IS', left: {type: 'column', name: 'revoked_at'}, right: {type: 'literal', value: null}},
      {type: 'simple', op: '=', left: {type: 'column', name: 'user_id'}, right: {type: 'literal', value: userId}},
    ]});
    assert.deepEqual(ast.orderBy, [['created_at', 'desc'], ['credential_id', 'asc']]);
    assert.equal(ast.limit, undefined);
  }
});

test('vault options select the deployment singleton for either authenticated viewer', /** Pin the deployment selector and one-row shape. */ async () => {
  for (const userId of ['alice', 'bob']) {
    const ast = await queryAST('vault.options', userId);
    assert.equal(ast.table, 'credential_vault_options');
    assert.deepEqual(ast.where, {
      type: 'simple', op: '=', left: {type: 'column', name: 'id'}, right: {type: 'literal', value: 'deployment'},
    });
    assert.equal(ast.limit, 1);
  }
});


test('vault endpoints require the verified owner and live rows in oldest-first order', /** Pin source isolation and deterministic endpoint ordering in real ZQL. */ async () => {
  for (const userId of ['alice', 'bob']) {
    const ast = await queryAST('vault.endpoints', userId);
    assert.equal(ast.table, 'vault_endpoint_rows');
    assert.deepEqual(ast.where, {type: 'and', conditions: [
      {type: 'simple', op: 'IS', left: {type: 'column', name: 'revoked_at'}, right: {type: 'literal', value: null}},
      {type: 'simple', op: '=', left: {type: 'column', name: 'user_id'}, right: {type: 'literal', value: userId}},
    ]});
    assert.deepEqual(ast.orderBy, [['created_at', 'asc'], ['endpoint_id', 'asc']]);
    assert.equal(ast.limit, undefined);
  }
});
