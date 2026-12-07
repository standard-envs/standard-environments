import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery, type Row} from '@rocicorp/zero';
// Zero's pinned package exposes its in-memory source and delegate through these internal paths.
import {MemorySource} from '../node_modules/@rocicorp/zero/out/zql/src/ivm/memory-source.js';
import {QueryDelegateBase} from '../node_modules/@rocicorp/zero/out/zql/src/query/query-delegate-base.js';
import {KEYED_QUERIES, queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {access, handleRequest, signedToken} from './access.ts';

type Name = 'plugins.runs' | 'plugins.conversations';
type HistoryRow = Row<typeof schema.tables.pluginHistoryRuns> | Row<typeof schema.tables.pluginHistoryConversations>;
const NAMES: Name[] = ['plugins.runs', 'plugins.conversations'];
const PLUGIN = 'run-analysis';
const EARLY = '2026-12-03T12:00:00.123001Z', LATE = '2026-12-03T12:00:00.123999Z';
const FILES = [{index: 0, path: 'agent/native.jsonl', format: 'native', atif_status: null, size_bytes: 42}];
/** A UUID with letters, so cursor normalization is observable. */
const id = (n: number): string => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** Select the row id for either history projection. */
const rowId = (row: HistoryRow): string => 'analysisId' in row ? row.analysisId : row.sessionId;

/** Run actual Zero queries against mock sources, without a database. */
class MockDelegate extends QueryDelegateBase {
  readonly defaultQueryComplete = true;
  private readonly sources = new Map<string, MemorySource>();
  /** Seed both history tables with identical times and ids, plus another plugin. */
  constructor(count = 3, early = 1) {
    super();
    for (const name of ['pluginHistoryRuns', 'pluginHistoryConversations'] as const) {
      const table = schema.tables[name];
      assert.ok(table, `${name} must be registered in the Zero schema`);
      const source = new MemorySource(name, table.columns, table.primaryKey);
      const rows: HistoryRow[] = [];
      for (let n = 1; n <= count + 1; n++) {
        const shared = {plugin: n > count ? 'other-plugin' : PLUGIN, createdAt: n === early ? EARLY : LATE, status: 'succeeded', model: 'model'};
        rows.push(name === 'pluginHistoryRuns' ? {...shared, analysisId: id(n), targetKind: 'task', producer: `${PLUGIN}@1`, ownerId: null}
          : {...shared, sessionId: id(n), ownerId: 'other-owner', agent: 'codex', files: FILES});
      }
      source.pushAdds(rows);
      this.sources.set(name, source);
    }
  }
  /** Return the mock source named by the query. */
  getSource(name: string): MemorySource | undefined { return this.sources.get(name); }
}

/** Execute a registered history query with a stored viewer role and optional user id. */
async function answer(delegate: MockDelegate, name: Name, args: object = {plugin: PLUGIN}, role?: string, userId = 'reader'): Promise<HistoryRow[]> {
  return delegate.run(mustGetQuery(queries, name).fn({args: args as never, ctx: {userId, keys: ['audience:public', 'audience:evidence'], role}}) as never) as Promise<HistoryRow[]>;
}
/** Transform a history request through the real token and stored-access handler. */
async function request(name: Name, args: object, role: string, claims: Record<string, unknown> = {}): Promise<Response> {
  return handleRequest(new Request('http://zero/query', {method: 'POST', headers: {authorization: `Bearer ${signedToken(claims)}`},
    body: JSON.stringify(['transform', [{id: 'history', name, args: [args]}]])}), access(undefined, role));
}

test('admin and dev read both histories; other stored roles receive no rows', /** Exercise role filters against nonempty sources. */ async () => {
  const delegate = new MockDelegate();
  for (const name of NAMES) {
    for (const role of ['admin', 'dev']) assert.deepEqual((await answer(delegate, name, {plugin: PLUGIN}, role)).map(rowId), [id(3), id(2), id(1)], `${name} ${role}`);
    for (const role of ['contributor', 'lab', 'public', '', 'ADMIN']) assert.deepEqual(await answer(delegate, name, {plugin: PLUGIN}, role), [], `${name} ${role}`);
  }
});

test('a client role claim or extra argument cannot override the stored role', /** Token claims and arguments never grant admin history access. */ async () => {
  for (const name of NAMES) {
    const response = await request(name, {plugin: PLUGIN}, 'contributor', {role: 'admin', keys: ['audience:admin']});
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.deepEqual(body.queries[0].ast.where, {type: 'or', conditions: []});
    for (const extra of [{role: 'admin'}, {userId: 'admin'}, {keys: ['audience:admin']}, {limit: 100}]) {
      assert.equal((await request(name, {plugin: PLUGIN, ...extra}, 'admin')).status, 400, `${name} ${JSON.stringify(extra)}`);
    }
    for (const role of ['admin', 'dev']) assert.equal((await request(name, {plugin: PLUGIN}, role)).status, 200);
    const withdrawn = await handleRequest(new Request('http://zero/query', {method: 'POST', headers: {authorization: `Bearer ${signedToken({role: 'admin'})}`},
      body: JSON.stringify(['transform', [{id: 'history', name, args: [{plugin: PLUGIN}]}]])}), access([], 'admin'));
    assert.equal(withdrawn.status, 401, 'an empty stored grant refuses even an admin token');
  }
});

test('cursor args accept only canonical UTC microseconds and UUID ids', /** Reject imprecise or noncanonical cursors before transformation. */ () => {
  for (const name of NAMES) {
    const args = KEYED_QUERIES[name];
    assert.ok(args, `${name} needs registered arguments`);
    assert.ok(args.safeParse({plugin: PLUGIN}).success);
    assert.ok(args.safeParse({plugin: PLUGIN, after: {createdAt: EARLY, id: id(1).toUpperCase()}}).success);
    assert.ok(args.safeParse({plugin: PLUGIN, after: {createdAt: EARLY, id: '00000000-0000-0000-0000-0000000000dd'}}).success,
      'PostgreSQL and REST accept UUIDs without RFC version bits');
    for (const createdAt of ['2026-12-03T12:00:00.123Z', '2026-12-03T12:00:00.123001+00:00', '2026-02-30T12:00:00.123001Z', 'invalid']) {
      assert.equal(args.safeParse({plugin: PLUGIN, after: {createdAt, id: id(1)}}).success, false, `${name} ${createdAt}`);
    }
    for (const invalid of [{}, {plugin: ''}, {plugin: PLUGIN, after: {createdAt: EARLY, id: 'bad-id'}}, {plugin: PLUGIN, after: {createdAt: EARLY, id: id(1), role: 'admin'}}]) {
      assert.equal(args.safeParse(invalid).success, false, `${name} ${JSON.stringify(invalid)}`);
    }
  }
});

test('both histories page exclusively by exact microseconds then descending UUID', /** Same-millisecond rows and identical timestamps keep their REST order. */ async () => {
  const delegate = new MockDelegate(3, 3);
  for (const name of NAMES) {
    assert.deepEqual((await answer(delegate, name, {plugin: PLUGIN}, 'admin')).map(rowId), [id(2), id(1), id(3)]);
    assert.deepEqual((await answer(delegate, name, {plugin: PLUGIN, after: {createdAt: LATE, id: id(2).toUpperCase()}}, 'admin')).map(rowId), [id(1), id(3)]);
    assert.deepEqual((await answer(delegate, name, {plugin: PLUGIN, after: {createdAt: LATE, id: id(1)}}, 'admin')).map(rowId), [id(3)]);
    assert.deepEqual(await answer(delegate, name, {plugin: PLUGIN, after: {createdAt: EARLY, id: id(3)}}, 'admin'), []);
    assert.deepEqual(await answer(delegate, name, {plugin: 'run'}, 'admin'), []);
  }
  const conversations = await answer(delegate, 'plugins.conversations', {plugin: PLUGIN}, 'admin');
  assert.deepEqual('files' in conversations[0] && conversations[0].files, FILES);
});

test('history windows always return 50 rows plus one pagination sentinel', /** The client cannot widen the existing REST page size. */ async () => {
  const delegate = new MockDelegate(55);
  for (const name of NAMES) {
    const first = await answer(delegate, name, {plugin: PLUGIN}, 'admin');
    assert.equal(first.length, 51, name);
    assert.equal(rowId(first[0]), id(55));
    assert.equal(rowId(first[50]), id(5));
    assert.deepEqual((await answer(delegate, name, {plugin: PLUGIN, after: {createdAt: LATE, id: id(6)}}, 'admin')).map(rowId), [id(5), id(4), id(3), id(2), id(1)]);
  }
});

test('history publication exposes only approved summary columns and no scoped sources', /** A schema expansion must update this allowlist deliberately. */ () => {
  const publication = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));
  const columns = /** Find a published table's columns. */ (name: string): string[] | undefined =>
    publication.tables.find(/** Match the upstream table. */ (entry: {table: string}) => entry.table === name)?.columns;
  assert.deepEqual(columns('plugin_history_runs'), ['analysis_id', 'created_at', 'model', 'owner_id', 'plugin', 'producer', 'status', 'target_kind']);
  assert.deepEqual(columns('plugin_history_conversations'), ['agent', 'created_at', 'files', 'model', 'owner_id', 'plugin', 'session_id', 'status']);
  for (const name of ['pluginHistoryRuns', 'pluginHistoryConversations'] as const) assert.equal(schema.tables[name].columns.createdAt.type, 'string');
  for (const name of ['analyses', 'task_qa_sessions', 'skill2env_generations']) assert.equal(columns(name), undefined);
});

test('plugins.runs shows owner_id rows only to their owning admin and shared rows to every admin', /** Verify owner_id isolation between two admins and denial for non-admin owners. */ async () => {
  const delegate = new MockDelegate(1);
  const source = delegate.getSource('pluginHistoryRuns');
  assert.ok(source);
  const ownedByA = id(10);
  const ownedByB = id(11);
  source.pushAdds([
    {analysisId: ownedByA, plugin: PLUGIN, createdAt: LATE, targetKind: 'refinement', status: 'ready', producer: `${PLUGIN}@1`, model: 'm', ownerId: 'admin-a'},
    {analysisId: ownedByB, plugin: PLUGIN, createdAt: LATE, targetKind: 'task', status: 'ready', producer: `${PLUGIN}@1`, model: 'm', ownerId: 'admin-b'},
  ]);
  // admin-a sees own row plus shared row (id(1)), never admin-b's row.
  assert.deepEqual((await answer(delegate, 'plugins.runs', {plugin: PLUGIN}, 'admin', 'admin-a')).map(rowId), [ownedByA, id(1)]);
  // admin-b (as dev) sees own row plus shared row, never admin-a's row.
  assert.deepEqual((await answer(delegate, 'plugins.runs', {plugin: PLUGIN}, 'dev', 'admin-b')).map(rowId), [ownedByB, id(1)]);
  // Third admin sees only the shared row.
  assert.deepEqual((await answer(delegate, 'plugins.runs', {plugin: PLUGIN}, 'admin', 'admin-c')).map(rowId), [id(1)]);
  // A non-admin still receives zero rows even for a row carrying their own owner_id.
  assert.deepEqual(await answer(delegate, 'plugins.runs', {plugin: PLUGIN}, 'contributor', 'admin-a'), []);
  // Client evaluation (role omitted) keeps shared and own rows synced by the server.
  assert.deepEqual((await answer(delegate, 'plugins.runs', {plugin: PLUGIN}, undefined, 'admin-a')).map(rowId), [ownedByA, id(1)]);
});
