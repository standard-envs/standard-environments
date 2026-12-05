import assert from 'node:assert/strict';
import test from 'node:test';
import {schema} from '../src/schema.ts';
import {KEYS, SECRET, TOKEN, access, handleRequest, signedToken} from './access.ts';

/** Ask the real handler to transform one plugin's saved source display. */
function request(args: unknown = {plugin: 'alert-triage'}, token = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST', headers: {Authorization: `Bearer ${token}`},
    body: JSON.stringify(['transform', [{id: 'sources', name: 'plugins.sources', args: [args]}]])});
}

/** One transformed equality condition. */
const equals = (column: string, value: string) =>
  ({type: 'simple', op: '=', left: {type: 'column', name: column}, right: {type: 'literal', value}});

test('stored admin and dev roles read only the requested plugin source display', /** Scope the singular answer by its plugin key. */ async () => {
  for (const role of ['admin', 'dev']) {
    for (const plugin of ['alert-triage', 'another-plugin']) {
      const response = await handleRequest(request({plugin}), access(KEYS, role));
      assert.equal(response.status, 200);
      const {ast} = (await response.json()).queries[0];
      assert.equal(ast.table, 'plugin_source_displays');
      assert.deepEqual(ast.where, equals('plugin', plugin));
      assert.equal(ast.limit, 1);
    }
  }
});

test('other stored roles receive no source rows even with admin token claims', /** Token claims cannot replace the stored role. */ async () => {
  for (const role of ['contributor', 'lab', 'owner', '']) {
    const response = await handleRequest(request({plugin: 'alert-triage'}, signedToken({role: 'admin', keys: ['audience:owner']})), access(KEYS, role));
    assert.equal(response.status, 200);
    const {ast} = (await response.json()).queries[0];
    assert.deepEqual(ast.where, {type: 'or', conditions: []});
  }
});

test('source query arguments cannot supply authority or omit the plugin', /** Reject malformed and escalating requests before reading access. */ async () => {
  const viewer = {secret: SECRET, held: /** Invalid arguments must not reach stored authorization. */ async () => {throw new Error('unexpected access read');}};
  for (const args of [{}, {plugin: 7}, {plugin: 'alert-triage', role: 'admin'}, {plugin: 'alert-triage', userId: 'admin'},
    {plugin: 'alert-triage', keys: ['audience:owner']}]) {
    assert.equal((await handleRequest(request(args), viewer)).status, 400);
  }
});

test('a later transform withdraws the source display after demotion', /** Stored role changes affect the next transform. */ async () => {
  let role = 'admin';
  const viewer = {secret: SECRET, held: /** Read the current stored role. */ async () => ({keys: KEYS, role})};
  const before = await handleRequest(request(), viewer);
  assert.equal(before.status, 200);
  assert.deepEqual((await before.json()).queries[0].ast.where, equals('plugin', 'alert-triage'));
  role = 'contributor';
  const after = await handleRequest(request(), viewer);
  assert.equal(after.status, 200);
  assert.deepEqual((await after.json()).queries[0].ast.where,
    {type: 'or', conditions: []});
});

test('source displays publish only the snapshot and revision, keeping trigger state private', /** Pin the credential boundary in both schema and publication. */ async () => {
  const published = await import('../publication.json', {with: {type: 'json'}});
  const columns = /** Locate the approved upstream table. */ (name: string) =>
    published.default.tables.find(/** Match the upstream name. */ entry => entry.table === name)?.columns;
  assert.deepEqual(columns('plugin_source_displays'), ['plugin', 'revision', 'view']);
  assert.equal(columns('plugin_trigger_state'), undefined);
  const display = schema.tables.pluginSourceDisplays;
  assert.ok('serverName' in display);
  assert.equal(display.serverName, 'plugin_source_displays');
  assert.deepEqual(display.primaryKey, ['plugin']);
  assert.deepEqual(display.columns, {plugin: {type: 'string', optional: false, customType: null},
    revision: {type: 'number', optional: false, customType: null}, view: {type: 'json', optional: false, customType: null}});
});
