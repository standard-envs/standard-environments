import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {KEYED_QUERIES, queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {publicationTables} from '../src/publication.ts';

/** Drop SQLite query logs. */
const silent: any = new Proxy(/** Supply a callable logger. */ function () {}, {
  get: /** Return the logger or a no-op. */ (_target, name) => name === 'withContext' ? () => silent : () => undefined,
  apply: /** Ignore direct log calls. */ () => undefined,
});
/** Stable lower-case UUIDs expose id tie-breaks. */
const id = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
// Review (mock query composition) does not hold: a mock cannot check Zero's actual cursor, ordering and count results;
// the in-memory query tests run in milliseconds and exercise the same query delegate the replica uses.
/** Build actual schema-shaped rows in an in-memory replica. */
function replica() {
  const db = new Database(silent, ':memory:');
  for (const name of ['datasetPipelineDefinitions', 'datasetPipelineRuns'] as const) {
    const table = schema.tables[name];
    db.exec(`CREATE TABLE "${name}" (${Object.keys(table.columns).map(/** Quote each client column. */ key => `"${key}"`).join(', ')}, PRIMARY KEY ("${table.primaryKey[0]}"))`);
    for (const n of [4, 2, 3, 1]) {
      const row: Record<string, string | number | null> = name === 'datasetPipelineDefinitions' ? {
        definitionId: id(n), catalogDatasetId: n === 4 ? 'Beta' : 'Alpha',
        manifestPath: n === 4 ? 'a.toml' : `${String.fromCharCode(96 + n)}.toml`,
        sourceId: 'fixture/source', sourceRevision: 'a'.repeat(40), family: 'fixture', readiness: 'runnable', taskCount: 1,
        adapterName: 'archipelago-to-harbor', adapterVersion: '1', mappingDigest: `sha256:${'a'.repeat(64)}`,
        catalogDigest: `sha256:${'b'.repeat(64)}`, blockedReasons: '[]', active: n === 4 ? 0 : 1, observedAt: 1000,
      } : {
        runId: id(n), definitionId: id(n), workflowId: `dataset-publish-${id(n)}`, status: 'queued', stage: 'queued',
        requestedBy: 'reader', forceAdd: 0, conversionIdentity: `sha256:${String(n).repeat(64)}`, manifestDigest: null,
        publicationDatasetId: null, taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null,
        dedupRatio: null, walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
        createdAt: n === 4 ? 2000 : 1000, startedAt: null, finishedAt: null,
      };
      const values = Object.keys(table.columns).map(/** Bind each explicitly populated published column. */ key => row[key]);
      db.prepare(`INSERT INTO "${name}" VALUES (${values.map(/** Create a placeholder. */ () => '?').join(', ')})`).run(...values);
    }
  }
  return new QueryDelegate(silent, db, schema);
}
/** Execute a named query with a signed-in reader's stored keys. */
async function answer(delegate: QueryDelegate, name: string, args: unknown = {}, keys = ['audience:public']): Promise<any> {
  return delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'reader', keys}}) as any);
}

test('active definitions use bounded windows, exact counts and all three REST sort keys', async () => {
  const delegate = replica();
  const first = await answer(delegate, 'datasetPipelines.definitions', {limit: 2});
  assert.deepEqual(first.map(/** Select ids in query order. */ (row: any) => row.definitionId), [id(1), id(2)]);
  const last = first[1];
  const next = await answer(delegate, 'datasetPipelines.definitions', {limit: 2, start: {
    catalogDatasetId: last.catalogDatasetId, manifestPath: last.manifestPath, definitionId: last.definitionId,
  }});
  assert.deepEqual(next.map(/** Select ids in query order. */ (row: any) => row.definitionId), [id(3)]);
  assert.equal(await answer(delegate, 'datasetPipelines.definitionCount'), 3);
});

test('runs sort newest first and tied ids ascending, while counts do not inherit the page limit', async () => {
  const delegate = replica();
  const first = await answer(delegate, 'datasetPipelines.runs', {limit: 2});
  assert.deepEqual(first.map(/** Select ids in query order. */ (row: any) => row.runId), [id(4), id(1)]);
  for (const field of ['taskTotal', 'failureTotal', 'logicalBytes', 'uniqueBytes', 'dedupRatio', 'walkSeconds', 'uploadSeconds']) {
    assert.equal(first[0][field], null, `${field} preserves SQL NULL`);
  }
  const next = await answer(delegate, 'datasetPipelines.runs', {limit: 2, start: {createdAt: 1000, runId: id(1)}});
  assert.deepEqual(next.map(/** Select ids in query order. */ (row: any) => row.runId), [id(2), id(3)]);
  assert.equal(await answer(delegate, 'datasetPipelines.runCount'), 4);
  assert.deepEqual(await answer(delegate, 'datasetPipelines.runs', {limit: 2}, ['audience:evidence']), first);
});

test('the publication excludes worker paths and admission reports and every list query has registered arguments', () => {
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
test('pipeline runs publish exactly the allowed REST list columns', () => {
  const runs = publicationTables().find(/** Select the run publication table. */ entry => entry.table === 'dataset_pipeline_runs');
  assert.ok(runs);
  assert.deepEqual(runs.columns, [
    'run_id', 'definition_id', 'workflow_id', 'status', 'stage', 'requested_by', 'force_add', 'conversion_identity',
    'manifest_digest', 'publication_dataset_id', 'task_total', 'failure_total', 'logical_bytes', 'unique_bytes',
    'dedup_ratio', 'walk_seconds', 'upload_seconds', 'replay_verified', 'error_code', 'error_detail',
    'created_at', 'started_at', 'finished_at',
  ].sort());
});
