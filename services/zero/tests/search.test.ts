import assert from 'node:assert/strict';
import test from 'node:test';
import type {Row} from '@rocicorp/zero';
import {MemorySource} from '../node_modules/@rocicorp/zero/out/zql/src/ivm/memory-source.js';
import {makeSourceChangeEdit, makeSourceChangeRemove} from '../node_modules/@rocicorp/zero/out/zql/src/ivm/source.js';
import {QueryDelegateBase} from '../node_modules/@rocicorp/zero/out/zql/src/query/query-delegate-base.js';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';
import {ACCOUNT, KEYS} from './access.ts';

/** Run named queries on Zero's memory sources without a database. */
class SearchReplica extends QueryDelegateBase {
  readonly defaultQueryComplete = true;
  private readonly sources = new Map<string, MemorySource>();

  /** Supply one source per table, including empty relationships. */
  getSource(name: keyof typeof schema.tables): MemorySource {
    const table = schema.tables[name];
    if (!this.sources.has(name)) this.sources.set(name, new MemorySource(name, table.columns, table.primaryKey));
    return this.sources.get(name)!;
  }

  /** Load rows with the schema's column types and keys. */
  add<T extends keyof typeof schema.tables>(name: T, ...rows: Row<typeof schema.tables[T]>[]) {
    this.getSource(name).pushAdds(rows);
  }
}

/** Stable replica IDs in numeric order. */
const id = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
const digest = 'sha256:' + 'a'.repeat(64);
const viewer = {userId: ACCOUNT, keys: KEYS};
const client = {userId: ACCOUNT};
const denied = {userId: ACCOUNT, keys: [`user:${ACCOUNT}`]};

/** A canonical publication, including the old version kept after replacement. */
function publication(datasetId: string, isCurrent = true): Row<typeof schema.tables.canonicalDatasetPublications> {
  return {datasetId, isCurrent, name: 'org/sample', version: isCurrent ? '2' : '1', sourceRevisionKind: 'git_commit',
    sourceRevisionValue: 'a'.repeat(40), converterName: 'fixture', converterVersion: '1', harborVersion: '1',
    sourceUpstream: 'urn:org:sample', sourceDigest: digest, sourcePublishedAt: null, licenseExpression: 'MIT',
    licenseSource: 'urn:org:license', notices: [], createdAt: 1000, signedInScoredRunCount: 0};
}

test('word and grouped facet reads require current signed-in publications', /** Keep exact matches and drop historical evidence. */ async () => {
  const replica = new SearchReplica();
  /** Add the same words and facets to two successive publications. */
  function addEvidence(datasetId: string) {
    const hit = {datasetId, directScore: 0, bestScore: 1, taskCount: 1, hits: 'AAE='};
    replica.add('benchmarkSearchWords', {...hit, word: 'finance'}, {...hit, word: 'finances'});
    replica.add('benchmarkSearchFacets', {datasetId, axis: 'app', vals: [['sheet', 1, 'AA==']]},
      {datasetId, axis: 'runtime', vals: [[2.5, 1, 'AA==']]}, {datasetId, axis: 'superseded', vals: [['true', 1, 'AA==']]});
  }
  /** Read the two projection types under the same viewer. */
  async function results(ctx: SyncContext) {
    const words = await replica.run(queries.search.word.fn({args: {word: 'finance'}, ctx}));
    const facets = await replica.run(queries.search.facets.fn({args: {axes: ['app', 'runtime']}, ctx}));
    return [words.map(/** Distinguish prefix and stale hits. */ row => [row.datasetId, row.word]),
      facets.map(/** Preserve numeric values. */ row => [row.datasetId, row.axis, row.vals[0][0]])];
  }
  const expected = [[[id(1), 'finance']], [[id(1), 'app', 'sheet'], [id(1), 'runtime', 2.5]]];
  addEvidence(id(1));
  assert.deepEqual(await results(client), expected);
  addEvidence(id(2));
  const current = publication(id(1));
  replica.add('canonicalDatasetPublications', current, publication(id(2), false));
  assert.deepEqual(await results(viewer), expected);
  assert.deepEqual(await results(denied), [[], []]);
  Array.from(replica.getSource('canonicalDatasetPublications').push(makeSourceChangeEdit({...current, isCurrent: false}, current)));
  assert.deepEqual(await results(viewer), [[], []]);
});

test('keyed search follows direct, shared, organization and operator task grants', /** Remove and restore a direct share. */ async () => {
  const replica = new SearchReplica();
  const own = `user:${ACCOUNT}`, org = `org_member:${id(7)}`, bench = `bench:${id(8)}`;
  const grants = [['audience:signed_in'], [own], ['user:other', own], ['user:other', org], ['user:other', bench], ['user:other']];
  for (const [index, keys] of grants.entries()) {
    const taskId = id(index + 1);
    replica.add('taskSearchKeyed', {taskId, digest, name: taskId, title: 'Finance', searchText: ' finance:3 ', facets: {app: ['sheet']}});
    if (index === 0) assert.deepEqual(await opened(client), [id(1)]);
    for (const key of ['audience:evidence', ...keys]) replica.add('taskKeys', {taskId, key});
  }
  /** Return the task IDs that would carry searchable text and facets. */
  async function opened(ctx: SyncContext) {
    const rows = await replica.run(queries.search.keyedTasks.fn({args: {}, ctx}));
    return rows.map(/** Project visible versions. */ row => row.taskId);
  }
  assert.deepEqual(await opened(viewer), [id(1), id(2), id(3)]);
  assert.deepEqual(await opened({...client, keys: [...KEYS, org, bench]}), [id(1), id(2), id(3), id(4), id(5)]);
  assert.deepEqual(await opened({...client, keys: [...KEYS, 'audience:evidence']}), [id(1), id(2), id(3), id(4), id(5), id(6)]);
  assert.deepEqual(await opened(denied), []);
  const share = {taskId: id(3), key: own};
  Array.from(replica.getSource('taskKeys').push(makeSourceChangeRemove(share)));
  assert.deepEqual(await opened(viewer), [id(1), id(2)]);
  replica.add('taskKeys', share);
  assert.deepEqual(await opened(viewer), [id(1), id(2), id(3)]);
});

test('a ranked member page keeps exact pairs, current pins and readable task versions', /** Cross two datasets and hydrate a page plus one. */ async () => {
  const replica = new SearchReplica();
  const synced = new SearchReplica();
  const members = [];
  for (const dataset of [1, 2, 3]) {
    const datasetId = id(dataset);
    replica.add('canonicalDatasetPublications', {...publication(datasetId, dataset !== 3), name: `org/sample${dataset}`});
    for (let ordinal = 0; ordinal < (dataset === 1 ? 52 : 2); ordinal++) {
      const taskId = id(100 * dataset + ordinal);
      const visible = taskId !== id(151);
      replica.add('taskKeys', {taskId, key: visible ? 'audience:signed_in' : 'user:other'}, {taskId, key: 'audience:evidence'});
      const task = {taskId, digest, name: taskId, title: 'Finance', appSlugs: ['sheet'], difficulty: null};
      replica.add('searchTasks', task);
      const member = {...task, datasetId, ordinal, taskDigest: digest, org: 'org', domain: null,
        category: null, tags: [], primaryDomainKey: null, primaryCapabilityKey: null, visibility: visible ? 'benchmark' : 'private',
        provenance: 'benchmark_reference', state: 'accepted', version: 1, forkedFromDigest: null, createdAt: 1000,
        searchText: taskId + ' finance', signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: null};
      replica.add('canonicalDatasetTaskMembers', member);
      if (taskId === id(201)) {
        synced.add('canonicalDatasetTaskMembers', member);
        synced.add('searchTasks', task);
      }
      if (dataset === 1 ? ordinal !== 1 : ordinal === 1) members.push({datasetId, ordinal});
    }
  }
  replica.add('taskSearchMcps', {taskId: id(100), digest, names: ['sheets']});
  for (const audience of ['public', 'signed_in'] as const) {
    replica.add('taskSearchMetrics', {taskId: id(100), digest, audience, source: 'internal_ge', modelCount: 0,
      strongestScore: null, weakestScore: null, meanScore: null, difficultyBand: null, typicalRuntimeSec: audience === 'public' ? 7 : 2.5});
  }
  const args = {members};
  const rows = await replica.run(queries.search.members.fn({args, ctx: viewer}));
  assert.equal(rows.length, 51);
  assert.deepEqual(rows.map(/** Compare both keys, including absent metrics. */ row => row.task?.taskId),
    [id(100), ...Array.from({length: 49}, /** Ordinals 2 through 50. */ (_, index) => id(102 + index)), id(201)]);
  assert.deepEqual(rows[0].task?.mcps?.names, ['sheets']);
  assert.equal(rows[0].task?.metrics?.typicalRuntimeSec, 2.5);
  assert.equal(rows[1].task?.metrics, undefined);
  assert.deepEqual(await replica.run(queries.search.members.fn({args, ctx: {userId: ACCOUNT, keys: ['audience:evidence']}})), []);
  const local = await synced.run(queries.search.members.fn({args, ctx: client}));
  assert.deepEqual(local.map(/** The synced pin has no local grant or publication. */ row => row.task?.taskId), [id(201)]);
  Array.from(replica.getSource('taskKeys').push(makeSourceChangeRemove({taskId: id(201), key: 'audience:signed_in'})));
  const revoked = await replica.run(queries.search.members.fn({args, ctx: viewer}));
  assert.deepEqual(revoked, rows.slice(0, -1));
});
