import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery, type Row} from '@rocicorp/zero';
// Zero's pinned package exposes its in-memory source and delegate only through these internal paths.
import {MemorySource} from '../node_modules/@rocicorp/zero/out/zql/src/ivm/memory-source.js';
import {QueryDelegateBase} from '../node_modules/@rocicorp/zero/out/zql/src/query/query-delegate-base.js';
import {KEYED_QUERIES, queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {publicationTables} from '../src/publication.ts';

/** Stable lower-case UUIDs expose id tie-breaks. */
const id = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** A published definition whose manifest and id orders disagree. */
function definition(n: number, manifestPath: string, active = true): Row<typeof schema.tables.datasetPipelineDefinitions> {
  return {definitionId: id(n), catalogDatasetId: n === 4 ? 'Beta' : 'Alpha', manifestPath,
    sourceId: 'fixture/source', sourceRevision: 'a'.repeat(40), family: 'fixture', readiness: 'runnable', taskCount: 1,
    adapterName: 'adapter', adapterVersion: '1', mappingDigest: `sha256:${'a'.repeat(64)}`,
    catalogDigest: `sha256:${'b'.repeat(64)}`, blockedReasons: [], active, observedAt: 1000};
}
/** A published run with nullable metrics and timestamps. */
function run(n: number): Row<typeof schema.tables.datasetPipelineRuns> {
  return {runId: id(n), definitionId: id(n), workflowId: `dataset-publish-${id(n)}`, status: 'succeeded', stage: 'complete',
    requestedBy: 'reader', forceAdd: false, conversionIdentity: `sha256:${'c'.repeat(64)}`, manifestDigest: null,
    publicationDatasetId: null, taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null,
    dedupRatio: null, walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
    createdAt: n === 4 ? 2000 : 1000, startedAt: null, finishedAt: null};
}
/** Supply in-memory sources to Zero's own query executor without a database. */
class MockDelegate extends QueryDelegateBase {
  readonly defaultQueryComplete = true;
  private readonly sources = new Map<string, MemorySource>();
  constructor() {
    super();
    const definitions = schema.tables.datasetPipelineDefinitions;
    const runs = schema.tables.datasetPipelineRuns;
    const definitionSource = new MemorySource('datasetPipelineDefinitions', definitions.columns, definitions.primaryKey);
    const runSource = new MemorySource('datasetPipelineRuns', runs.columns, runs.primaryKey);
    definitionSource.pushAdds([definition(1, 'b.toml'), definition(2, 'c.toml'), definition(3, 'a.toml'), definition(4, 'a.toml', false)]);
    runSource.pushAdds([run(4), run(2), run(3), run(1)]);
    this.sources.set('datasetPipelineDefinitions', definitionSource);
    this.sources.set('datasetPipelineRuns', runSource);
  }
  /** Find the source the query names. */
  getSource(name: string): MemorySource | undefined { return this.sources.get(name); }
}
/** Execute a named query with a signed-in reader's stored keys. */
async function answer(delegate: MockDelegate, name: string, args: unknown = {}, keys = ['audience:public']): Promise<any> {
  return delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'reader', keys}}) as any);
}

test('active definitions use bounded windows, exact counts and all three REST sort keys', /** Path order wins when ids sort differently. */ async () => {
  const delegate = new MockDelegate();
  const first = await answer(delegate, 'datasetPipelines.definitions', {limit: 2});
  assert.deepEqual(first.map(/** Select ids in query order. */ (row: Row<typeof schema.tables.datasetPipelineDefinitions>) => row.definitionId), [id(3), id(1)]);
  const last = first[1];
  const next = await answer(delegate, 'datasetPipelines.definitions', {limit: 2, start: {
    catalogDatasetId: last.catalogDatasetId, manifestPath: last.manifestPath, definitionId: last.definitionId,
  }});
  assert.deepEqual(next.map(/** Select ids in query order. */ (row: Row<typeof schema.tables.datasetPipelineDefinitions>) => row.definitionId), [id(2)]);
  assert.equal(await answer(delegate, 'datasetPipelines.definitionCount'), 3);
});

test('runs sort newest first and tied ids ascending, while counts do not inherit the page limit', /** Execute run windows and their scalar count. */ async () => {
  const delegate = new MockDelegate();
  const first = await answer(delegate, 'datasetPipelines.runs', {limit: 2});
  assert.deepEqual(first.map(/** Select ids in query order. */ (row: Row<typeof schema.tables.datasetPipelineRuns>) => row.runId), [id(4), id(1)]);
  for (const field of ['taskTotal', 'failureTotal', 'logicalBytes', 'uniqueBytes', 'dedupRatio', 'walkSeconds', 'uploadSeconds']) {
    assert.equal(first[0][field], null, `${field} preserves null`);
  }
  const next = await answer(delegate, 'datasetPipelines.runs', {limit: 2, start: {createdAt: 1000, runId: id(1)}});
  assert.deepEqual(next.map(/** Select ids in query order. */ (row: Row<typeof schema.tables.datasetPipelineRuns>) => row.runId), [id(2), id(3)]);
  assert.equal(await answer(delegate, 'datasetPipelines.runCount'), 4);
  assert.deepEqual(await answer(delegate, 'datasetPipelines.runs', {limit: 2}, ['audience:evidence']), first);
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
