import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {queries} from '../src/queries.ts';
import {access, ACCOUNT, handleRequest, TOKEN} from './access.ts';
import {publicSchema} from '../src/public-schema.ts';

/** A signed-in catalog transform request, or one with no token for the public path. */
function request(token: string | null = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'catalog', name: 'harnesses.catalog', args: [{}]}]])});
}

test('harness catalog selects one deployment row for signed-in viewers', /** Check the exact transformed singleton selection by role. */ async () => {
  for (const role of ['contributor', 'admin']) {
    const response = await handleRequest(request(), access(undefined, role));
    assert.equal(response.status, 200, role);
    const result = await response.json();
    assert.equal(result.userID, ACCOUNT);
    const ast = result.queries[0].ast;
    assert.equal(ast.table, 'harness_catalog');
    assert.deepEqual(ast.where, {
      type: 'simple', op: '=', left: {type: 'column', name: 'id'},
      right: {type: 'literal', value: 'deployment'},
    });
    assert.equal(ast.limit, 1);
  }
});

test('catalog materializes as one row, not an array with a limit', /** The client materializer follows the query result format, not only its AST limit. */ () => {
  const query = mustGetQuery(queries, 'harnesses.catalog').fn({args: {}, ctx: {userId: ACCOUNT}});
  const {format} = query as unknown as {format: {singular?: boolean}};
  assert.equal(format.singular, true);
});

test('harness catalog refuses anonymous and keyless viewers', /** The query stays on the signed-in route. */ async () => {
  assert.equal((await handleRequest(request(null), access())).status, 401);
  assert.equal((await handleRequest(request(), access([], 'contributor'))).status, 401);
});

test('Zero publishes only the catalog payload and keeps it out of the public schema', /** The digest remains writer-only. */ () => {
  const publication = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));
  const catalog = publication.tables.find((table: {table: string}) => table.table === 'harness_catalog');
  assert.deepEqual(catalog.columns, ['catalog', 'id']);
  assert.equal(Object.keys(publicSchema.tables).includes('harnessCatalog'), false);
});
