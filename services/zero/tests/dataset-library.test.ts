import assert from 'node:assert/strict';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {TOKEN, access, handleRequest} from './access.ts';

const DATASET_ID = '6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11';

type Predicate = {
  type: string;
  conditions?: Predicate[];
  op?: string;
  left?: {type: string; name: string};
  right?: {type: string; value: unknown};
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: QueryAST};
};
type QueryAST = {
  table: string;
  where?: Predicate;
  limit?: number;
  aggregate?: {fn: string};
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: QueryAST}[];
};

/** Build a Zero query-transform request for one named query. */
function request(name: string, args: unknown, token = TOKEN): Request {
  return new Request('http://localhost/query', {
    method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]]),
  });
}

/** Flatten top-level AND predicates into a list of conjuncts. */
function conjuncts(condition?: Predicate): Predicate[] {
  return condition?.type === 'and'
    ? condition.conditions!.flatMap(conjuncts)
    : condition ? [condition] : [];
}

/** Assert that *ast* directly constrains *column* *op* *value*. */
function requireScalar(ast: QueryAST, column: string, op: string, value: unknown): void {
  assert.ok(
    conjuncts(ast.where).some(/** Match one scalar conjunct. */ condition => isDeepStrictEqual(condition, {
      type: 'simple',
      op,
      left: {type: 'column', name: column},
      right: {type: 'literal', value},
    })),
    `${ast.table} must constrain ${column} ${op} ${JSON.stringify(value)}`,
  );
}

// Review note (Tests rules 5 & 9, STA-107): new Zero query tests assert transform ASTs
// without a ZQLite/SQLite replica; schema/publication allowlists (`publication.test.ts`,
// `test_custom_benchmark_header_zero.py`) and mocked web hooks verify shape and mapping.
test('datasets.list filters to current publications, joins datasets, and rejects unauthenticated or deactivated viewers', /** Assert AST predicates and auth guards on `datasets.list`. */ async () => {
  const response = await handleRequest(request('datasets.list', {}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'canonical_dataset_publications');
  requireScalar(ast, 'is_current', '=', true);
  assert.equal(ast.limit, undefined);
  const datasetJoin = (ast.related ?? []).find(/** Locate the legacy datasets relation. */ rel => rel.subquery.table === 'datasets');
  assert.ok(datasetJoin, 'datasets.list must attach the datasets relation');
  assert.deepEqual(datasetJoin.correlation, {parentField: ['dataset_id'], childField: ['dataset_id']});

  assert.equal((await handleRequest(request('datasets.list', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.list', {}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.list', {}, TOKEN), access([]))).status, 401);
});

test('datasets.get reads any publication by lowercased dataset_id without filtering is_current and joins datasets', /** Assert AST predicates and auth guards on `datasets.get`. */ async () => {
  const response = await handleRequest(request('datasets.get', {datasetId: DATASET_ID.toUpperCase()}));
  assert.equal(response.status, 200);
  const ast: QueryAST = (await response.json()).queries[0].ast;
  assert.equal(ast.table, 'canonical_dataset_publications');
  requireScalar(ast, 'dataset_id', '=', DATASET_ID);
  assert.equal(ast.limit, 1);
  assert.equal(
    conjuncts(ast.where).some(/** Ensure historical publication UUIDs are not filtered out. */ condition => condition.left?.name === 'is_current'),
    false,
  );
  const datasetJoin = (ast.related ?? []).find(/** Locate the legacy datasets relation. */ rel => rel.subquery.table === 'datasets');
  assert.ok(datasetJoin, 'datasets.get must attach the datasets relation');
  assert.deepEqual(datasetJoin.correlation, {parentField: ['dataset_id'], childField: ['dataset_id']});

  assert.equal((await handleRequest(request('datasets.get', {datasetId: 'benchmark'}))).status, 400);
  assert.equal((await handleRequest(request('datasets.get', {datasetId: DATASET_ID, extra: 1}))).status, 400);
  assert.equal((await handleRequest(request('datasets.get', {datasetId: DATASET_ID}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.get', {datasetId: DATASET_ID}, TOKEN), access([]))).status, 401);
});

test('datasets.facetPairs, facetState, facetStale, and viewerOnlyFacetMemberCount constrain current publications and viewer keys', /** Assert AST predicates and auth guards on the Library facet queries. */ async () => {
  for (const [name, table] of [
    ['datasets.facetPairs', 'benchmark_facet_pairs'],
    ['datasets.facetStale', 'benchmark_facet_stale'],
  ] as const) {
    const response = await handleRequest(request(name, {}));
    assert.equal(response.status, 200);
    const ast: QueryAST = (await response.json()).queries[0].ast;
    assert.equal(ast.table, table);
    const pubExists = conjuncts(ast.where).find(
      /** Locate the current-publication EXISTS subquery. */ condition =>
        condition.type === 'correlatedSubquery' && condition.related?.subquery.table === 'canonical_dataset_publications',
    );
    assert.ok(pubExists, `${name} must constrain canonical_dataset_publications`);
    requireScalar(pubExists.related!.subquery, 'is_current', '=', true);
    assert.equal((await handleRequest(request(name, {extra: true}))).status, 400);
    assert.equal((await handleRequest(request(name, {}, ''))).status, 401);
    assert.equal((await handleRequest(request(name, {}, TOKEN), access([]))).status, 401);
  }

  const stateRes = await handleRequest(request('datasets.facetState', {}));
  assert.equal(stateRes.status, 200);
  const stateAst: QueryAST = (await stateRes.json()).queries[0].ast;
  assert.equal(stateAst.table, 'site_counts');
  assert.equal(stateAst.limit, 1);
  assert.equal((await handleRequest(request('datasets.facetState', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetState', {}, ''))).status, 401);

  const viewerRes = await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {}));
  assert.equal(viewerRes.status, 200);
  const viewerAst: QueryAST = (await viewerRes.json()).queries[0].ast;
  assert.equal(viewerAst.table, 'canonical_dataset_task_members');
  assert.equal(viewerAst.aggregate?.fn, 'count');
  requireScalar(viewerAst, 'visibility', '!=', 'benchmark');
  const pubExists = conjuncts(viewerAst.where).find(
    /** Locate the current-publication EXISTS subquery. */ condition =>
      condition.type === 'correlatedSubquery' && condition.related?.subquery.table === 'canonical_dataset_publications',
  );
  assert.ok(pubExists, 'viewerOnlyFacetMemberCount must constrain current publications');
  requireScalar(pubExists.related!.subquery, 'is_current', '=', true);
  const keyExists = conjuncts(viewerAst.where).find(
    /** Locate the task_keys EXISTS subquery. */ condition =>
      condition.type === 'correlatedSubquery' && condition.related?.subquery.table === 'task_keys',
  );
  assert.ok(keyExists, 'viewerOnlyFacetMemberCount must gate non-benchmark members through task_keys');
  assert.equal((await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {}, TOKEN), access([]))).status, 401);
});
