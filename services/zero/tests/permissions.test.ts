import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
import {HELD_DEADLINE_MS} from '../src/handler.ts';
import {permissionsReader, readerClient, runCountReader} from '../src/permissions.ts';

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

// Review finding (no real-schema test of deactivation) shown invalid: Tests rules 5 and 9 bar a database
// here (STA-107, STA-445). handler.test.ts refuses an account whose stored list is empty; the trigger that
// empties it on deactivation is schema code no database-free test reaches.
test('the reader returns the stored list, role and email, and empty ones for an unknown account', /** Answer the
 *  read from rows the test hands it. */ async () => {
  const bound: unknown[][] = [];
  const queries: string[] = [];
  const stored = [{permissions: ['user:alice', 'org:acme'], role: 'lab', email: 'alice@example.com'}];
  assert.deepEqual(await permissionsReader(answering(stored, bound, queries))('alice'), {keys: ['user:alice', 'org:acme'], role: 'lab', email: 'alice@example.com'});
  assert.deepEqual(await permissionsReader(answering([], bound, queries))('nobody'), {keys: [], role: '', email: null});
  assert.deepEqual(bound, [['alice'], ['nobody']]);
  const expectedQuery = 'SELECT permissions, role, lower(email) AS email FROM public.users WHERE user_id = ?';
  assert.deepEqual(queries, [expectedQuery, expectedQuery]);
});

test('the run count reader binds the keys as one list, and gives no counts until Postgres has estimated the run table', /** Answer
 *  with each estimate Postgres can hold, recording what the read binds. */ async () => {
  for (const [estimate, expected] of [['19490', {runs: 19490, keys: {'cb:a': 7693}}], ['-1', undefined], [null, undefined]] as const) {
    const bound: unknown[][] = [], queries: string[] = [];
    const sql = (/** A template records its text and values; `sql(list)` returns the list it would bind. */ (strings: TemplateStringsArray | string[], ...values: unknown[]) =>
      'raw' in strings ? (queries.push(strings.join('?').replace(/\s+/g, ' ')), bound.push(values), Promise.resolve([{runs: estimate, keys: {'cb:a': 7693}}]))
        : {listed: strings}) as unknown as postgres.Sql;
    assert.deepEqual(await runCountReader(sql)(['cb:a', 'user:b']), expected, `estimate ${estimate}`);
    assert.deepEqual(bound, [[{listed: ['cb:a', 'user:b']}]]);
    assert.deepEqual(queries, ["SELECT (SELECT reltuples::bigint FROM pg_class WHERE oid = 'public.run_list_rows'::regclass) AS runs, (SELECT coalesce(json_object_agg(key, held), '{}') "
      + 'FROM (SELECT key, count(*) AS held FROM public.run_list_keys WHERE key IN ? GROUP BY key) AS counted) AS keys']);
  }
});
