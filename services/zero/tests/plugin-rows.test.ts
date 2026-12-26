import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery, type AST} from '@rocicorp/zero';
import {handleQueryRequest} from '@rocicorp/zero/server';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

type Name = 'plugins.cards' | 'plugins.picks' | 'plugins.serviceCredentials' | 'plugins.settings' | 'plugins.roleSettings';

/** Transform the actual named plugin query for this viewer and stored role. */
async function queryAST(name: Name, role: string): Promise<AST> {
  const result = await handleQueryRequest({schema, userID: 'alice', query: new URLSearchParams(),
    body: ['transform', [{id: 'plugin-read', name, args: [{}]}]],
    handler: /** Apply the registered query with the verified viewer context. */ (query, args) =>
      mustGetQuery(queries, query).fn({args, ctx: {userId: 'alice', role}})});
  assert.ok(!Array.isArray(result) && result.kind === 'QueryResponse' && 'queries' in result);
  const transformed = result.queries[0];
  assert.ok('ast' in transformed);
  return transformed.ast;
}

/** One equality condition as a transformed AST spells it. */
const equals = (column: string, value: string) =>
  ({type: 'simple', op: '=', left: {type: 'column', name: column}, right: {type: 'literal', value}});

test('an admin reads every card and every shared pick', /** Closed plugins stay visible to admins. */ async () => {
  for (const role of ['admin', 'dev']) {
    for (const [name, table] of [['plugins.cards', 'plugin_cards'], ['plugins.settings', 'plugin_settings'],
      ['plugins.roleSettings', 'plugin_role_settings']] as const) {
      const ast = await queryAST(name, role);
      assert.equal(ast.table, table);
      assert.equal(ast.where, undefined, `${name} ${role}`);
    }
  }
});

test('anyone else reads the cards open to everyone and Harbor checks', /** A closed plugin's card stays with admins. */ async () => {
  for (const role of ['contributor', 'lab', '']) {
    const ast = await queryAST('plugins.cards', role);
    assert.deepEqual(ast.where, {type: 'or', conditions: [equals('launch', 'everyone'), equals('plugin', 'harbor-checks')]});
  }
});

test('anyone else receives no shared pick', /** A non-admin never syncs an admin's pick. */ async () => {
  for (const role of ['contributor', 'lab', '']) {
    for (const name of ['plugins.settings', 'plugins.roleSettings'] as const) {
      const ast = await queryAST(name, role);
      // An empty OR matches no row, whatever a stored key holds.
      assert.deepEqual(ast.where, {type: 'or', conditions: []}, `${name} ${role}`);
    }
  }
});

test('own picks open by the token account alone, for an admin too', /** Saved picks stay with their owner. */ async () => {
  for (const role of ['admin', 'contributor']) {
    const ast = await queryAST('plugins.picks', role);
    assert.equal(ast.table, 'user_plugin_picks');
    assert.deepEqual(ast.where, equals('user_id', 'alice'));
  }
});

test('service picks follow the token owner for every role', /** No shared service choices. */ async () => {
  for (const role of ['admin', 'dev', 'contributor']) {
    const ast = await queryAST('plugins.serviceCredentials', role);
    assert.equal(ast.table, 'user_plugin_credentials');
    assert.deepEqual(ast.where, equals('user_id', 'alice'));
  }
});

test('the pick tables publish their route flag and never who saved a switch', /** Keep `updated_by` out of the replica. */ async () => {
  const published = await import('../publication.json', {with: {type: 'json'}});
  const columns = /** One table's published columns. */ (name: string): string[] =>
    published.default.tables.find(/** The table of that name. */ (entry: {table: string}) => entry.table === name)?.columns ?? [];
  assert.deepEqual(columns('plugin_cards'), ['card', 'launch', 'plugin']);
  assert.deepEqual(columns('user_plugin_credentials'), ['credential_id', 'plugin', 'slot', 'user_id']);
  for (const name of ['plugin_settings', 'plugin_role_settings', 'user_plugin_picks']) {
    assert.ok(columns(name).includes('via_gateway'), name);
    assert.ok(!columns(name).includes('updated_by'), name);
  }
});
