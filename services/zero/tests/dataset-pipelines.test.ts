import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {KEYED_QUERIES} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {publicationTables} from '../src/publication.ts';
import {access, handleRequest, TOKEN} from './access.ts';

type Row = Record<string, string | number | boolean | null>;
type QueryAST = {table: string; where?: {type: string; op: string; left: {name: string}; right: {value: unknown}};
  orderBy?: [string, 'asc' | 'desc'][]; start?: {row: Row; exclusive: boolean}; limit?: number; aggregate?: {fn: string}};
/** Stable lower-case UUIDs expose id tie-breaks. */
const id = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** Transform the named production query using a mocked authenticated viewer. */
async function query(name: string, args: unknown = {}, keys?: string[]): Promise<QueryAST> {
  const request = new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify(['transform', [{id: 'q1', name, args: [args]}]])});
  const response = await handleRequest(request, keys ? access(keys) : undefined);
  assert.equal(response.status, 200);
  return (await response.json()).queries[0].ast;
}
/** Compare rows by the order actually emitted in the transformed query. */
function compare(ast: QueryAST, left: Row, right: Row): number {
  for (const [field, direction] of ast.orderBy ?? []) {
    const a = left[field], b = right[field];
    assert.ok(a !== null && a !== undefined && b !== null && b !== undefined);
    if (a !== b) return (a < b ? -1 : 1) * (direction === 'asc' ? 1 : -1);
  }
  return 0;
}
/** Apply the small transform subset used here to fixture rows, without a database. */
function answer(ast: QueryAST, source: Row[]): Row[] | number {
  let rows = [...source];
  if (ast.where) {
    assert.equal(ast.where.type, 'simple'); assert.equal(ast.where.op, '=');
    const {left, right} = ast.where;
    rows = rows.filter(/** Apply the query's equality predicate. */ row => row[left.name] === right.value);
  }
  if (ast.aggregate) { assert.equal(ast.aggregate.fn, 'count'); return rows.length; }
  if (ast.orderBy) rows.sort(/** Apply the query's ordered columns. */ (a, b) => compare(ast, a, b));
  if (ast.start) {
    const {row, exclusive} = ast.start;
    rows = rows.filter(/** Apply the query's cursor boundary. */ item => exclusive ? compare(ast, item, row) > 0 : compare(ast, item, row) >= 0);
  }
  return ast.limit === undefined ? rows : rows.slice(0, ast.limit);
}
/** Fixture order makes path order and id order disagree without duplicating the production logical key. */
const definitions: Row[] = [
  {definition_id: id(1), catalog_dataset_id: 'Alpha', manifest_path: 'b.toml', active: true},
  {definition_id: id(2), catalog_dataset_id: 'Alpha', manifest_path: 'c.toml', active: true},
  {definition_id: id(3), catalog_dataset_id: 'Alpha', manifest_path: 'a.toml', active: true},
  {definition_id: id(4), catalog_dataset_id: 'Beta', manifest_path: 'a.toml', active: false},
];
/** Runs share timestamps so the ID tie-break is observable. */
const runs: Row[] = [4, 2, 3, 1].map(/** Give every run its production ordering fields. */ n => ({
  run_id: id(n), created_at: n === 4 ? 2000 : 1000,
}));

test('active definitions use bounded windows, exact counts and all three REST sort keys', /** Exercise the real query transform on adversarial fixture keys. */ async () => {
  const firstQuery = await query('datasetPipelines.definitions', {limit: 2});
  assert.equal(firstQuery.table, 'dataset_pipeline_definitions');
  assert.deepEqual(firstQuery.orderBy, [['catalog_dataset_id', 'asc'], ['manifest_path', 'asc'], ['definition_id', 'asc']]);
  const first = answer(firstQuery, definitions) as Row[];
  assert.deepEqual(first.map(/** Select ids in query order. */ row => row.definition_id), [id(3), id(1)]);
  const nextQuery = await query('datasetPipelines.definitions', {limit: 2, start: {
    catalogDatasetId: 'Alpha', manifestPath: 'b.toml', definitionId: id(1),
  }});
  assert.deepEqual(nextQuery.start, {row: {catalog_dataset_id: 'Alpha', manifest_path: 'b.toml', definition_id: id(1)}, exclusive: true});
  const next = answer(nextQuery, definitions) as Row[];
  assert.deepEqual(next.map(/** Select ids in query order. */ row => row.definition_id), [id(2)]);
  const countQuery = await query('datasetPipelines.definitionCount');
  assert.equal(countQuery.limit, undefined);
  assert.equal(answer(countQuery, definitions), 3);
});

test('runs sort newest first and tied ids ascending, while counts do not inherit the page limit', /** Exercise tie order, cursor and the unbounded count. */ async () => {
  const firstQuery = await query('datasetPipelines.runs', {limit: 2});
  assert.equal(firstQuery.table, 'dataset_pipeline_runs');
  assert.deepEqual(firstQuery.orderBy, [['created_at', 'desc'], ['run_id', 'asc']]);
  assert.deepEqual(await query('datasetPipelines.runs', {limit: 2}, ['audience:evidence']), firstQuery);
  const first = answer(firstQuery, runs) as Row[];
  assert.deepEqual(first.map(/** Select ids in query order. */ row => row.run_id), [id(4), id(1)]);
  const nextQuery = await query('datasetPipelines.runs', {limit: 2, start: {createdAt: 1000, runId: id(1)}});
  assert.deepEqual(nextQuery.start, {row: {created_at: 1000, run_id: id(1)}, exclusive: true});
  const next = answer(nextQuery, runs) as Row[];
  assert.deepEqual(next.map(/** Select ids in query order. */ row => row.run_id), [id(2), id(3)]);
  const countQuery = await query('datasetPipelines.runCount');
  assert.equal(countQuery.limit, undefined);
  assert.equal(answer(countQuery, runs), 4);
});

test('the publication excludes worker paths and admission reports and every list query has registered arguments', /** Check the published fields and registered reads. */ () => {
  const tables = publicationTables().filter(/** Select pipeline tables. */ entry => entry.table.startsWith('dataset_pipeline_'));
  assert.equal(tables.length, 2);
  for (const entry of tables) {
    assert.ok(!entry.columns.some(/** Reject private payloads and paths. */ column => ['dataset_root', 'tasks_path', 'admission_report'].includes(column)));
  }
  const definitionFields = Object.keys(schema.tables.datasetPipelineDefinitions.columns);
  assert.deepEqual(definitionFields.sort(), ['definitionId', 'catalogDatasetId', 'manifestPath', 'sourceId', 'sourceRevision',
    'family', 'readiness', 'taskCount', 'adapterName', 'adapterVersion', 'mappingDigest', 'catalogDigest', 'blockedReasons', 'active', 'observedAt'].sort());
  assert.ok(!definitionFields.includes('taskIndexPath'));
  for (const name of ['definitions', 'definitionCount', 'runs', 'runCount']) assert.ok(KEYED_QUERIES[`datasetPipelines.${name}`]);
  const committed = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));
  assert.deepEqual(committed.tables.filter(/** Select pipeline tables. */ (entry: any) => entry.table.startsWith('dataset_pipeline_')), tables);
});

/** An explicit allowlist catches any newly published run column, including private fields not named by the denylist. */
test('pipeline runs publish exactly the allowed REST list columns', /** Check the run publication allowlist. */ () => {
  const runs = publicationTables().find(/** Select the run publication table. */ entry => entry.table === 'dataset_pipeline_runs');
  assert.ok(runs);
  assert.deepEqual(runs.columns, [
    'run_id', 'definition_id', 'workflow_id', 'status', 'stage', 'requested_by', 'force_add', 'conversion_identity',
    'manifest_digest', 'publication_dataset_id', 'task_total', 'failure_total', 'logical_bytes', 'unique_bytes',
    'dedup_ratio', 'walk_seconds', 'upload_seconds', 'replay_verified', 'error_code', 'error_detail',
    'created_at', 'started_at', 'finished_at',
  ].sort());
});
