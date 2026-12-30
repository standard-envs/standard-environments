import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
import {HELD_DEADLINE_MS} from '../src/handler.ts';
import {permissionsReader, readerClient, runCountReader} from '../src/permissions.ts';
import {runDrivers} from '../src/queries.ts';

/** Answer from rows while recording the SQL template and bound values. */
function answering(rows: {permissions: string[]; role: string; email: string | null}[], bound: unknown[][], queries: string[]): postgres.Sql {
  return ((/** Record the query and values bound into the read. */ strings: TemplateStringsArray, ...values: unknown[]) => {
    queries.push(strings.join('?'));
    bound.push(values);
    return Promise.resolve(rows);
  }) as unknown as postgres.Sql;
}

test('the reader client bounds every read with the server-side statement timeout, by default the held deadline', /** Read
 *  the client's parsed options, which open no connection. */ async t => {
  const bounded = readerClient('postgresql://ge:ge@localhost:5432/ge_test_reader', 50);
  const defaultDeadline = readerClient('postgresql://ge:ge@localhost:5432/ge_test_reader');
  t.after(/** Close both clients. */ () => Promise.all([bounded.end({timeout: 1}), defaultDeadline.end({timeout: 1})]));
  assert.equal(bounded.options.connection.statement_timeout, 50);
  assert.equal(defaultDeadline.options.connection.statement_timeout, HELD_DEADLINE_MS);
});

test('the reader client has the server plan every read with its own values, never a cached generic plan', /** Read the
 *  client's parsed options, which open no connection. */ async t => {
  const reader = readerClient('postgresql://ge:ge@localhost:5432/ge_test_reader');
  t.after(/** Close the client. */ () => reader.end({timeout: 1}));
  assert.equal(reader.options.connection.plan_cache_mode, 'force_custom_plan');
});

// Review finding (no real-schema test of deactivation) shown invalid: Tests rules 5 and 9 bar a database
// here (STA-107, STA-445). handler.test.ts refuses an account whose stored list is empty; the trigger that
// empties it on deactivation is schema code no database-free test reaches.
test('the reader returns the stored list, role and email, and empty ones for an unknown account', /** Answer the
 *  read from rows the test hands it. */ async () => {
  const bound: unknown[][] = [];
  const queries: string[] = [];
  const stored = [{permissions: ['user:alice', 'org:acme'], permissions_generation: '17', role: 'lab', email: 'alice@example.com'}];
  assert.deepEqual(await permissionsReader(answering(stored, bound, queries))('alice'),
    {keys: ['user:alice', 'org:acme'], permissionsGeneration: 17, role: 'lab', email: 'alice@example.com'});
  assert.deepEqual(await permissionsReader(answering([], bound, queries))('nobody'), {keys: [], role: '', email: null});
  assert.deepEqual(bound, [['alice'], ['nobody']]);
  const expectedQuery = 'SELECT permissions, permissions_generation, role, lower(email) AS email FROM public.users WHERE user_id = ?';
  assert.deepEqual(queries, [expectedQuery, expectedQuery]);
});

/** A statement or fragment as postgres.js builds it, before it is sent. */
type Fragment = {strings: readonly string[]; values: unknown[]};
/** A postgres.js stand-in: each awaited statement is recorded with its fragments inlined, binds the other values as `?`, and calls *answer*;
 *  `sql(list)` returns the list it would bind. */
function rendering(answer: (statement: string) => object, statements: string[], bound: unknown[][]): postgres.Sql {
  const isFragment = /** Whether *value* is a fragment postgres.js inlines, not a value it binds. */ (value: unknown): value is Fragment =>
    typeof value === 'object' && value !== null && 'strings' in value;
  /** A fragment's text, its nested fragments inlined and its values collected in order. */
  const render = ({strings, values}: Fragment, collected: unknown[]): string => strings.reduce((text, part, n) => {
    const value = values[n - 1], fragments = [value].flat();
    return text + (fragments.length && fragments.every(isFragment) ? fragments.map(inner => render(inner, collected)).join(' ')
      : (collected.push(value), '?')) + part;
  });
  const build = /** Build a fragment, which runs when awaited. */ (strings: TemplateStringsArray | string[], ...values: unknown[]) => 'raw' in strings
    ? {strings, values, /** Record the statement as it would be sent, and return its answer. */ then(resolve: (rows: object[]) => void) {
      const collected: unknown[] = [];
      const statement = render({strings, values}, collected).replace(/\s+/g, ' ');
      statements.push(statement);
      bound.push(collected);
      resolve([answer(statement)]);
    }} : {listed: strings};
  return Object.assign(build, {array: /** Bind one array parameter. */ (array: string[]) => ({array})}) as unknown as postgres.Sql;
}

test('the run count reader binds the keys as one list and answers each key that holds runs', /** Render the reads it sends over a stand-in client. */ async () => {
  const statements: string[] = [], bound: unknown[][] = [];
  assert.deepEqual(await runCountReader(rendering(() => ({keys: {'cb:a': 7693}}), statements, bound)).keys(['cb:a', 'user:b']), {'cb:a': 7693});
  assert.deepEqual(statements, ["SELECT coalesce(json_object_agg(key, held), '{}') AS keys "
    + 'FROM (SELECT key, count(*) AS held FROM public.run_list_keys WHERE key IN ? GROUP BY key) AS counted']);
  assert.deepEqual(bound, [[{listed: ['cb:a', 'user:b']}]]);
});

test('mixed run lists share one database statement for their distinct walks', /** Read a dense benchmark, an older dataset and a duplicate benchmark list. */ async () => {
  const benchmark = '00000000-0000-4000-8000-000000000001', dataset = '00000000-0000-4000-8000-000000000002';
  const benchmarkKey = `cb:open:${benchmark}`, datasetKey = `dataset:${dataset}`;
  const statements: string[] = [], bound: unknown[][] = [];
  const reader = runCountReader(rendering(statement => statement.startsWith('SELECT coalesce')
    ? {keys: {[benchmarkKey]: 91, [datasetKey]: 63}} : {fills: [true, false]}, statements, bound));
  const dense = {scope: {customBenchmarkId: benchmark}}, old = {scope: {datasetId: dataset, grouped: false}};
  const choices = await runDrivers(reader, [dense, old, dense], {userId: 'alice', keys: ['audience:signed_in']});
  assert.equal(statements.length, 2, 'one read counts the keys and one reads both distinct walks');
  assert.deepEqual(Object.values(choices ?? {}), [null, datasetKey]);
});

test('each batched walk reads runs in window order and binds the shared viewer keys once', /** Walk newest first
 *  with no bound over ungrouped runs, then oldest first after a cursor and from `since` over all, purged runs kept. */ async () => {
  const statements: string[] = [], bound: unknown[][] = [];
  const reader = runCountReader(rendering(() => ({fills: [true, false]}), statements, bound));
  const scopeKeys = ['cb:open:a', 'cb:org_member:b:a'], viewer = ['audience:public', 'user:b'];
  assert.deepEqual(await reader.fills([{walk: {sets: [['cb:a']], order: 'desc', grouped: false, includePurged: false}, within: 7693},
    {walk: {sets: [scopeKeys], order: 'asc', since: 1000, start: {submittedAt: 2000, jobId: 'j'}, includePurged: true}, within: 70}], viewer), [true, false]);
  /** The walk's SQL, read in *order* with *where*, *kept* and *scope* as its predicates. */
  const walk = (where: string, order: string, kept: string, scope: string) => 'EXISTS (SELECT 1 FROM (SELECT job_id, grouped, purged FROM public.run_list_rows '
    + `WHERE ${where} ORDER BY submitted_at ${order}, job_id DESC LIMIT ?) AS walked CROSS JOIN viewer WHERE ${kept} AND EXISTS (SELECT 1 FROM public.run_list_keys AS held `
    + `WHERE held.job_id = walked.job_id AND held.key ${scope}) AND EXISTS (SELECT 1 FROM public.run_list_keys AS held `
    + 'WHERE held.job_id = walked.job_id AND held.key = ANY(viewer.keys)) OFFSET ?)';
  assert.deepEqual(statements, ['WITH viewer AS NOT MATERIALIZED (SELECT ?::text[] AS keys) SELECT ARRAY[ '
    + walk('TRUE AND TRUE', 'DESC', 'walked.grouped = ? AND NOT walked.purged', '= ?') + ' , '
    + walk('submitted_at >= to_timestamp(?::float8 / 1000) AND submitted_at >= to_timestamp(?::float8 / 1000) '
      + 'AND (submitted_at <> to_timestamp(?::float8 / 1000) OR job_id < ?::uuid)', 'ASC', 'TRUE AND TRUE', '= ANY(?::text[])') + '] AS fills']);
  assert.deepEqual(bound, [[{array: viewer}, 7693, false, 'cb:a', 50, 1000, 2000, 2000, 'j', 70, {array: scopeKeys}, 50]]);
});
