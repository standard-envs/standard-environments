import assert from 'node:assert/strict';
import test from 'node:test';
import {isDeepStrictEqual} from 'node:util';
import {KEYED_QUERIES} from '../src/queries.ts';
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

test('datasets.facets, facetState, and viewerOnlyFacetMemberCount constrain current publications and viewer keys', /** Assert AST predicates and auth guards on the Library facet queries. */ async () => {
  const facetsRes = await handleRequest(request('datasets.facets', {}));
  assert.equal(facetsRes.status, 200);
  const facetsAst: QueryAST = (await facetsRes.json()).queries[0].ast;
  assert.equal(facetsAst.table, 'canonical_dataset_publications');
  requireScalar(facetsAst, 'is_current', '=', true);
  const relatedTables = (facetsAst.related ?? []).map(/** Extract related table names from the atomic snapshot query. */ rel => rel.subquery.table).sort();
  assert.deepEqual(relatedTables, [
    'benchmark_facet_count_stale',
    'benchmark_facet_counts',
    'benchmark_facet_pairs',
    'benchmark_facet_stale',
    'benchmark_facet_viewer_only_stale',
    'datasets',
  ]);
  assert.equal((await handleRequest(request('datasets.facets', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facets', {}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.facets', {}, TOKEN), access([]))).status, 401);

  const stateRes = await handleRequest(request('datasets.facetState', {}));
  assert.equal(stateRes.status, 200);
  const stateAst: QueryAST = (await stateRes.json()).queries[0].ast;
  assert.equal(stateAst.table, 'site_counts');
  assert.equal(stateAst.limit, 1);
  assert.equal((await handleRequest(request('datasets.facetState', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetState', {}, ''))).status, 401);

  const viewerKeys = ['audience:signed_in', 'user:viewer-1'];
  const viewerRes = await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {}), access(viewerKeys));
  assert.equal(viewerRes.status, 200);
  const viewerAst: QueryAST = (await viewerRes.json()).queries[0].ast;
  assert.equal(viewerAst.table, 'benchmark_facet_viewer_only_counts');
  assert.equal(viewerAst.aggregate?.fn, 'count');
  requireScalar(viewerAst, 'key', 'IN', viewerKeys);
  assert.equal(
    conjuncts(viewerAst.where).some(/** Ensure no correlated subquery or join to large tables remains. */ condition => condition.type === 'correlatedSubquery'),
    false,
  );
  assert.equal((await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.viewerOnlyFacetMemberCount', {}, TOKEN), access([]))).status, 401);
});

test('datasets.facetSummaries reads one summary row per current publication without pairs or counts', /** Assert `datasets.facetSummaries` attaches `benchmark_facet_summaries` and omits raw pairs and counts. */ async () => {
  const res = await handleRequest(request('datasets.facetSummaries', {}));
  assert.equal(res.status, 200);
  const ast: QueryAST = (await res.json()).queries[0].ast;
  assert.equal(ast.table, 'canonical_dataset_publications');
  requireScalar(ast, 'is_current', '=', true);
  const relatedTables = (ast.related ?? []).map(/** Extract related table names from the summary query. */ rel => rel.subquery.table).sort();
  assert.deepEqual(relatedTables, [
    'benchmark_facet_stale',
    'benchmark_facet_summaries',
    'benchmark_facet_summary_stale',
    'benchmark_facet_viewer_only_stale',
    'datasets',
  ]);
  assert.equal((await handleRequest(request('datasets.facetSummaries', {extra: true}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetSummaries', {}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.facetSummaries', {}, TOKEN), access([]))).status, 401);
});

test('datasets.facetCounts narrows benchmark_facet_counts to the selected single-taxonomy filter', /** Assert `datasets.facetCounts` filters domain/capability keys and rejects empty filters. */ async () => {
  for (const [args, domainOp, domainVal, capOp, capVal] of [
    [{domainKey: 'finance_accounting', capabilityKey: null}, '=', 'finance_accounting', 'IS', null],
    [{domainKey: null, capabilityKey: 'tool_api_use'}, 'IS', null, '=', 'tool_api_use'],
    [{domainKey: 'finance_accounting', capabilityKey: 'tool_api_use'}, '=', 'finance_accounting', '=', 'tool_api_use'],
  ] as const) {
    const res = await handleRequest(request('datasets.facetCounts', args));
    assert.equal(res.status, 200);
    const ast: QueryAST = (await res.json()).queries[0].ast;
    assert.equal(ast.table, 'canonical_dataset_publications');
    requireScalar(ast, 'is_current', '=', true);
    const relatedTables = (ast.related ?? []).map(/** Extract related table names from the counts query. */ rel => rel.subquery.table).sort();
    assert.deepEqual(relatedTables, [
      'benchmark_facet_count_stale',
      'benchmark_facet_counts',
      'benchmark_facet_stale',
      'benchmark_facet_viewer_only_stale',
      'datasets',
    ]);
    const countsJoin = (ast.related ?? []).find(/** Locate the narrowed facet counts relation. */ rel => rel.subquery.table === 'benchmark_facet_counts');
    assert.ok(countsJoin, 'datasets.facetCounts must attach benchmark_facet_counts');
    requireScalar(countsJoin.subquery, 'domain_key', domainOp, domainVal);
    requireScalar(countsJoin.subquery, 'capability_key', capOp, capVal);
  }
  assert.equal((await handleRequest(request('datasets.facetCounts', {domainKey: null, capabilityKey: null}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetCounts', {domainKey: '', capabilityKey: null}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetCounts', {domainKey: 'finance_accounting', capabilityKey: null, extra: 1}))).status, 400);
  assert.equal((await handleRequest(request('datasets.facetCounts', {domainKey: 'finance_accounting', capabilityKey: null}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.facetCounts', {domainKey: 'finance_accounting', capabilityKey: null}, TOKEN), access([]))).status, 401);
});

test('datasets.searchWord takes one token under the Library separator rule', /** Check the named argument schema without running a query. */ () => {
  const args = KEYED_QUERIES['datasets.searchWord'];
  for (const separator of ['\u0000', ' ', '\t', '\u0085', '\u001c']) {
    assert.equal(args.safeParse({word: `first${separator}second`}).success, false);
    assert.equal(args.safeParse({word: separator}).success, false);
  }
  assert.equal(args.safeParse({word: 'mcp\ufeffserver'}).success, true);
  assert.equal(args.safeParse({word: '\ufeff'}).success, true);
  assert.equal(args.safeParse({word: 'x'.repeat(201)}).success, true);
});

test('datasets.searchWord lowers its argument with the pinned Python 3.13 rule', /** Unicode 15.1 keeps U+A7CE uncased, so `A\u03a3` before it takes final sigma. */ async () => {
  for (const [word, pattern] of [['\ua7ce', '%\ua7ce%'], ['\ua7cf', '%\ua7cf%'], ['A\u03a3\ua7ce', '%a\u03c2\ua7ce%']]) {
    const res = await handleRequest(request('datasets.searchWord', {word}));
    assert.equal(res.status, 200);
    const ast: QueryAST = (await res.json()).queries[0].ast;
    const exists = conjuncts(ast.where).find(/** The chunk check. */ condition => condition.type === 'correlatedSubquery') as
      (Predicate & {related?: {subquery: QueryAST}}) | undefined;
    requireScalar(exists!.related!.subquery, 'words', 'LIKE', pattern);
  }
});

test('datasets.searchWord rejects a storage separator before the transform', /** A malformed token fails argument validation even without viewer keys. */ async () => {
  const res = await handleRequest(request('datasets.searchWord', {word: 'mcp\u0000server'}), access([]));
  assert.equal(res.status, 400);
});

test('datasets.searchWord matches one lowercase literal word in a current publication\'s chunks, parent-driven', /** Assert the word-set search AST and its auth guards. */ async () => {
  const res = await handleRequest(request('datasets.searchWord', {word: 'Play%wright_\\'}));
  assert.equal(res.status, 200);
  const ast: QueryAST = (await res.json()).queries[0].ast;
  assert.equal(ast.table, 'canonical_dataset_publications');
  requireScalar(ast, 'is_current', '=', true);
  const exists = conjuncts(ast.where).find(/** The chunk check. */ condition => condition.type === 'correlatedSubquery') as
    (Predicate & {flip?: boolean}) | undefined;
  assert.ok(exists, 'datasets.searchWord must check the chunks with EXISTS');
  assert.equal(exists.op, 'EXISTS');
  assert.equal(exists.flip, false);
  assert.equal(exists.related?.subquery.table, 'benchmark_search_chunks');
  assert.deepEqual(exists.related?.correlation, {parentField: ['dataset_id'], childField: ['dataset_id']});
  requireScalar(exists.related!.subquery, 'words', 'LIKE', '%play\\%wright\\_\\\\%');

  assert.equal((await handleRequest(request('datasets.searchWord', {word: ''}))).status, 400);
  assert.equal((await handleRequest(request('datasets.searchWord', {word: 'x', extra: 1}))).status, 400);
  assert.equal((await handleRequest(request('datasets.searchWord', {word: 'x'}, ''))).status, 401);
  assert.equal((await handleRequest(request('datasets.searchWord', {word: 'x'}, TOKEN), access([]))).status, 401);
});
