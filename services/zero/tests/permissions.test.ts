import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
import {HELD_DEADLINE_MS} from '../src/handler.ts';
import {permissionsReader, readerClient} from '../src/permissions.ts';

/** A tagged-template client that answers every read with *rows* and records each read's bound values. */
function answering(rows: {permissions: string[]; role: string}[], bound: unknown[][]): postgres.Sql {
  return ((/** Record the values bound into the read. */ _strings: TemplateStringsArray, ...values: unknown[]) => {
    bound.push(values);
    return Promise.resolve(rows);
  }) as unknown as postgres.Sql;
}

test('the reader client bounds every read with the server-side statement timeout, by default the held deadline', /** Read
 *  the client's parsed options, which open no connection. */ async t => {
  const bounded = readerClient('postgresql://ge:ge@localhost:5432/ge_test_reader', 50);
  const unbounded = readerClient('postgresql://ge:ge@localhost:5432/ge_test_reader');
  t.after(/** Close both clients. */ () => Promise.all([bounded.end({timeout: 1}), unbounded.end({timeout: 1})]));
  assert.equal(bounded.options.connection.statement_timeout, 50);
  assert.equal(unbounded.options.connection.statement_timeout, HELD_DEADLINE_MS);
});

// Review finding (no real-schema test of deactivation) shown invalid: Tests rules 5 and 9 bar a database
// here (STA-107, STA-445). handler.test.ts refuses an account whose stored list is empty; the trigger that
// empties it on deactivation is schema code no database-free test reaches.
test('the reader returns the stored list and role, and an empty list and role for an unknown account', /** Answer the
 *  read from rows the test hands it. */ async () => {
  const bound: unknown[][] = [];
  const stored = [{permissions: ['user:alice', 'org:acme'], role: 'lab'}];
  assert.deepEqual(await permissionsReader(answering(stored, bound))('alice'), {keys: ['user:alice', 'org:acme'], role: 'lab'});
  assert.deepEqual(await permissionsReader(answering([], bound))('nobody'), {keys: [], role: ''});
  assert.deepEqual(bound, [['alice'], ['nobody']]);
});
