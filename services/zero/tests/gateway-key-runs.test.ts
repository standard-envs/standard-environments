import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {publicSchema} from '../src/public-schema.ts';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';
import {ACCOUNT, SECRET, TOKEN, access, handleRequest, signedToken} from './access.ts';

type Row = Record<string, string | number | boolean | null>;
type Predicate = {type: string; op?: string; conditions?: Predicate[];
  left?: {name: string}; right?: {value: unknown}};
type Ast = {table: string; where?: Predicate; orderBy?: [string, 'asc' | 'desc'][]; limit?: number;
  related?: {correlation: {parentField: string[]; childField: string[]}; subquery: Ast}[]};

/** Ask the real transform handler for one SE key's stored run summaries. */
function request(args: unknown = {prefix: 'key-a'}, token = TOKEN): Request {
  return new Request('http://localhost/query', {method: 'POST',
    headers: token ? {Authorization: `Bearer ${token}`} : {},
    body: JSON.stringify(['transform', [{id: 'runs', name: 'apiKeys.runs', args: [args]}]])});
}

/** Transform one viewer's request without consulting a database. */
async function astFor(prefix = 'key-a', userId = ACCOUNT): Promise<Ast> {
  const response = await handleRequest(request({prefix}, signedToken({sub: userId})));
  assert.equal(response.status, 200);
  return (await response.json()).queries[0].ast;
}

/** Flatten conjuncts without accepting a guard hidden beneath an OR. */
function conjuncts(predicate?: Predicate): Predicate[] {
  return predicate?.type === 'and' ? predicate.conditions!.flatMap(conjuncts) : predicate ? [predicate] : [];
}

/** Apply the transformed predicate to mocked summary and key rows. */
function matches(predicate: Predicate | undefined, row: Row): boolean {
  if (!predicate) return true;
  if (predicate.type === 'and') return predicate.conditions!.every(/** Every conjunct must hold. */ condition => matches(condition, row));
  if (predicate.type === 'simple' && ['=', 'IS'].includes(predicate.op!)) return row[predicate.left!.name] === predicate.right!.value;
  throw new Error(`Unexpected predicate: ${JSON.stringify(predicate)}`);
}

/** Read mocked rows using the real handler's scope and sort instructions. */
function answer(ast: Ast, tables: Record<string, Row[]>): Row[] {
  return tables[ast.table].filter(/** Keep rows authorized by the actual query. */ row => matches(ast.where, row))
    .sort(/** Compare sort columns with SQLite's null ordering. */ (left, right) => {
      for (const [column, direction] of ast.orderBy ?? []) {
        const a = left[column], b = right[column];
        const result = a === b ? 0 : a === null ? -1 : b === null ? 1 : a < b ? -1 : 1;
        if (result) return direction === 'asc' ? result : -result;
      }
      return 0;
    });
}

test('key runs require the token owner, selected active key and composite child scope', /** Pin the owned key anchor and its ordered summaries. */ async () => {
  const ast = await astFor();
  const query = mustGetQuery(queries, 'apiKeys.runs').fn({args: {prefix: 'key-a'}, ctx: {userId: ACCOUNT}}) as unknown as {
    format: {singular: boolean; relationships: {runs: {singular: boolean}}};
  };
  assert.equal(query.format.singular, true);
  assert.equal(query.format.relationships.runs.singular, false);
  assert.equal(ast.table, 'api_keys');
  assert.equal(ast.limit, 1);
  const guards = conjuncts(ast.where);
  for (const [name, value, op] of [['user_id', ACCOUNT, '='], ['prefix', 'key-a', '='], ['revoked_at', null, 'IS']]) {
    assert.ok(guards.some(/** Find the required equality outside OR. */ condition => condition.type === 'simple' && condition.op === op
      && condition.left?.name === name && condition.right?.value === value), name as string);
  }
  const runs = ast.related?.find(/** Find the summary child query. */ relation => relation.subquery.table === 'gateway_key_runs');
  assert.ok(runs);
  assert.deepEqual(runs.correlation, {parentField: ['prefix', 'user_id'], childField: ['se_key_prefix', 'user_id']});
  assert.deepEqual(runs.subquery.orderBy, [['started_at', 'desc'], ['run_id', 'desc']]);
});

/** Read summaries through the actual key anchor and its correlated child scope. */
function keyAnswer(ast: Ast, tables: Record<string, Row[]>) {
  const key = answer(ast, tables)[0];
  if (!key) return undefined;
  const relation = ast.related!.find(/** Locate the summaries relation. */ child => child.subquery.table === 'gateway_key_runs')!;
  const children = answer(relation.subquery, tables).filter(/** Apply the actual composite relationship. */ child =>
    relation.correlation.parentField.every(/** Compare owner and prefix. */ (parent, index) => key[parent] === child[relation.correlation.childField[index]]));
  return {...key, runs: children};
}

test('mocked summaries exclude other owners and prefixes while sorting ties and null dates', /** Evaluate real query scope against adversarial summary rows. */ async () => {
  const tables = {api_keys: [{prefix: 'key-a', user_id: ACCOUNT, revoked_at: null}, {prefix: 'key-b', user_id: 'other', revoked_at: null},
    {prefix: 'empty-key', user_id: ACCOUNT, revoked_at: null}, {prefix: 'revoked-key', user_id: ACCOUNT, revoked_at: 1}], gateway_key_runs: [
    {user_id: ACCOUNT, se_key_prefix: 'key-a', run_id: 'a', started_at: 20},
    {user_id: ACCOUNT, se_key_prefix: 'key-a', run_id: 'z', started_at: null},
    {user_id: ACCOUNT, se_key_prefix: 'key-a', run_id: 'b', started_at: 20},
    {user_id: ACCOUNT, se_key_prefix: 'key-a', run_id: 'c', started_at: 30},
    {user_id: 'other', se_key_prefix: 'key-a', run_id: 'leaked-owner', started_at: 99},
    {user_id: ACCOUNT, se_key_prefix: 'key-b', run_id: 'wrong-key-owner', started_at: 99},
    {user_id: ACCOUNT, se_key_prefix: 'removed-key', run_id: 'deleted-key', started_at: 99},
    {user_id: ACCOUNT, se_key_prefix: 'revoked-key', run_id: 'revoked', started_at: 99},
  ]};
  assert.deepEqual(keyAnswer(await astFor(), tables)?.runs.map(/** Keep the ordered run id. */ row => row.run_id), ['c', 'b', 'a', 'z']);
  assert.deepEqual(keyAnswer(await astFor('empty-key'), tables)?.runs, []);
  for (const prefix of ['key-b', 'removed-key', 'revoked-key']) assert.equal(keyAnswer(await astFor(prefix), tables), undefined);
  assert.equal(keyAnswer(await astFor('key-a', 'other'), tables), undefined);
});

test('key runs refuse anonymous and keyless readers and client-supplied authority', /** Validate signed-in registration and strict prefix-only arguments. */ async () => {
  assert.equal((await handleRequest(request({prefix: 'key-a'}, ''))).status, 401);
  assert.equal((await handleRequest(request(), access([]))).status, 401);
  const unread = {secret: SECRET, held: /** Invalid arguments must fail before authorization is read. */ async () => {throw new Error('unexpected access read');}};
  for (const args of [{}, {prefix: 1}, {prefix: 'key-a', userId: 'other'}, {prefix: 'key-a', keys: ['audience:owner']}]) {
    assert.equal((await handleRequest(request(args), unread)).status, 400);
  }
});

test('key run schema and publication expose aggregate display fields only', /** Pin all summary columns and keep raw call records private. */ async () => {
  const published = (await import('../publication.json', {with: {type: 'json'}})).default;
  const columns = ['cache_read_tokens', 'cache_read_tokens_known', 'cache_write_tokens', 'cache_write_tokens_known',
    'call_count', 'completion_tokens', 'completion_tokens_known', 'cost_usd', 'cost_usd_known', 'ended_at',
    'has_session', 'prompt_tokens', 'prompt_tokens_known', 'run_id', 'se_key_prefix', 'started_at', 'user_id'];
  assert.deepEqual(published.tables.find(/** Locate the summary publication. */ entry => entry.table === 'gateway_key_runs')?.columns, columns);
  assert.equal(published.tables.find(/** Raw records remain private. */ entry => entry.table === 'gateway_call_records'), undefined);
  assert.equal('gatewayKeyRuns' in publicSchema.tables, false);
  const summary = (schema.tables as Record<string, {serverName?: string; primaryKey: readonly string[];
    columns: Record<string, {serverName?: string; type: string; optional: boolean}>}>).gatewayKeyRuns;
  assert.ok(summary);
  assert.equal(summary.serverName, 'gateway_key_runs');
  assert.deepEqual(summary.primaryKey, ['userId', 'seKeyPrefix', 'runId']);
  assert.deepEqual(Object.entries(summary.columns).map(/** Read upstream column names. */ ([name, column]) => column.serverName ?? name).sort(), columns);
  assert.equal(summary.columns.costUsd.type, 'number');
  for (const name of ['startedAt', 'endedAt']) assert.deepEqual(summary.columns[name],
    {type: 'number', optional: true, customType: null, serverName: name === 'startedAt' ? 'started_at' : 'ended_at'});
});
