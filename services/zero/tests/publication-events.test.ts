import assert from 'node:assert/strict';
import {setTimeout as delay} from 'node:timers/promises';
import test, {type TestContext} from 'node:test';
import postgres from 'postgres';
import {fingerprint, PUBLICATION_CHANNEL, readPublication, watchPublication} from '../src/publication-fingerprint.ts';

/** Expose a single event's completion without a polling wait. */
function event<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
}

/** Own metadata-only publication fixtures without requiring logical replication. */
async function fixture(t: TestContext) {
  // Review: Git rule 9 records affected local checks; PR CI intentionally runs no tests.
  // Run this integration fixture with an owned ZERO_TEST_DATABASE_URL.
  const url = process.env.ZERO_TEST_DATABASE_URL;
  if (!url) { t.skip('ZERO_TEST_DATABASE_URL must name an owned ge_test database'); return; }
  assert.match(new URL(url).pathname, /^\/ge_test/);
  const suffix = `${process.pid}_${Math.random().toString(16).slice(2)}`;
  const name = `ge_zero_events_${suffix}`;
  const table = `ge_zero_rows_${suffix}`;
  const admin = postgres(url, {max: 1, onnotice: () => {}});
  const sql = postgres(url, {max: 1, onnotice: () => {}, connection: {application_name: name}});
  t.after(async () => {
    await sql.end({timeout: 1});
    await admin.unsafe(`DROP PUBLICATION IF EXISTS ${name}`);
    await admin.unsafe(`DROP TABLE IF EXISTS ${table}`);
    await admin.end({timeout: 1});
  });
  await admin.unsafe(`CREATE TABLE ${table} (a int primary key, b int)`);
  await admin.unsafe(`CREATE PUBLICATION ${name} FOR TABLE ${table} (a)`);
  return {url, name, table, admin, sql};
}

/** Fail a missing event at a bounded deadline without polling application state. */
async function deadline<T>(promise: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const timeout = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error('publication event deadline')), 3000);
  });
  try { return await Promise.race([promise, timeout]); }
  finally { clearTimeout(timer!); }
}

test('LISTEN precedes the initial snapshot; unchanged commits, rollback and idle do not restart', async t => {
  const f = await fixture(t);
  if (!f) return;
  const queries: string[] = [];
  const sql = postgres(f.url, {max: 1, debug: (_id, query) => { queries.push(query); }});
  const changed = event<void>();
  const watcher = watchPublication(f.name, sql, changed.resolve, changed.reject);
  t.after(() => watcher.close());
  const initial = await watcher.start();
  assert.equal(initial, fingerprint(await readPublication(f.name, {url: f.url})));
  assert.ok(queries.findIndex(q => q.startsWith('listen ')) < queries.findIndex(q => q.includes('pg_publication_tables')));
  const startupReads = queries.filter(q => q.includes('pg_publication_tables')).length;
  await delay(350);
  assert.equal(queries.filter(q => q.includes('pg_publication_tables')).length, startupReads);
  await f.admin.notify(PUBLICATION_CHANNEL, 'another_publication');
  await delay(50);
  assert.equal(queries.filter(q => q.includes('pg_publication_tables')).length, startupReads);
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  await sql`SELECT 1`;
  await assert.rejects(f.admin.begin(async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    throw new Error('rollback');
  }), /rollback/);
  let restarted = false;
  void changed.promise.then(() => { restarted = true; });
  await delay(50);
  assert.equal(restarted, false);
  await f.admin.begin(async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    await delay(50);
    assert.equal(restarted, false, 'uncommitted publication DDL cannot wake the watcher');
  });
  await deadline(changed.promise);
});

for (const wake of ['notification', 'reconnect']) {
  test(`a ${wake} during the first snapshot is drained before startup returns`, async t => {
    const f = await fixture(t);
    if (!f) return;
    const snapshot = event<void>();
    const release = event<void>();
    const notified = event<void>();
    let subscriptions = 0;
    let reads = 0;
    const sql = new Proxy(f.sql, {
      /** Observe actual delivery before releasing the first snapshot. */
      get(target, property, receiver) {
        if (property !== 'listen') return Reflect.get(target, property, receiver);
        return (channel: string, callback: (value: string) => void, onlisten: () => void) => target.listen(channel, value => {
          callback(value);
          notified.resolve();
        }, () => { onlisten(); if (++subscriptions > 1) notified.resolve(); });
      },
      /** Hold the first actual database result while its commit notification arrives. */
      apply(target, receiver, args) {
        const query = Reflect.apply(target, receiver, args);
        if (!String(args[0]).includes('pg_publication_tables') || ++reads !== 1) return query;
        return query.then(async (rows: unknown) => { snapshot.resolve(); await release.promise; return rows; });
      },
    });
    const watcher = watchPublication(f.name, sql, () => assert.fail('startup must choose the latest fingerprint'), error => { throw error; });
    t.after(() => watcher.close());
    const starting = watcher.start();
    await deadline(snapshot.promise);
    await f.admin.begin(async tx => {
      await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
      if (wake === 'notification') await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    });
    if (wake === 'reconnect') {
      const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${f.name} AND query LIKE 'listen %'`;
      assert.equal(listeners.length, 1);
      await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
    }
    await deadline(notified.promise);
    release.resolve();
    assert.equal(await starting, fingerprint(await readPublication(f.name, {url: f.url})));
    assert.equal(reads, 2);
  });
}

test('reconnect fingerprints durable DDL without a delivered notification', async t => {
  const f = await fixture(t);
  if (!f) return;
  const changed = event<void>();
  const watcher = watchPublication(f.name, f.sql, changed.resolve, changed.reject);
  t.after(() => watcher.close());
  await watcher.start();
  await f.admin.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
  const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${f.name} AND query LIKE 'listen %'`;
  assert.equal(listeners.length, 1);
  // No NOTIFY: terminating the listener forces a reconnect to recover durable state.
  await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
  await deadline(changed.promise);
});

test('startup fingerprints a publication change committed before subscription', async t => {
  const f = await fixture(t);
  if (!f) return;
  await f.admin.begin(async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
  });
  const watcher = watchPublication(f.name, f.sql, () => assert.fail('startup must adopt committed state'), error => { throw error; });
  t.after(() => watcher.close());
  assert.equal(await watcher.start(), fingerprint(await readPublication(f.name, {url: f.url})));
});

test('a failed first snapshot rejects startup without invoking the failure callback', async t => {
  const f = await fixture(t);
  if (!f) return;
  const error = new Error('initial read unavailable');
  let reads = 0;
  let failures = 0;
  const sql = new Proxy(f.sql, {
    /** Reject the first publication snapshot after the listener connects. */
    apply(target, receiver, args) {
      if (String(args[0]).includes('pg_publication_tables')) { reads++; return Promise.reject(error); }
      return Reflect.apply(target, receiver, args);
    },
  });
  const watcher = watchPublication(f.name, sql, () => assert.fail('a failed snapshot cannot establish a change'), () => { failures++; });
  t.after(() => watcher.close());
  await assert.rejects(watcher.start(), received => received === error);
  assert.equal(reads, 1);
  assert.equal(failures, 0);
});

test('a failed event read invokes the restart path once and issues no quiet retries', async t => {
  const f = await fixture(t);
  if (!f) return;
  let reads = 0;
  const sql = new Proxy(f.sql, {
    /** Refuse a later snapshot while leaving startup on the real database. */
    apply(target, receiver, args) {
      if (String(args[0]).includes('pg_publication_tables') && ++reads > 1) return Promise.reject(new Error('read unavailable'));
      return Reflect.apply(target, receiver, args);
    },
  });
  const failure = event<unknown>();
  const watcher = watchPublication(f.name, sql, () => assert.fail('failed reads cannot establish a change'), failure.resolve);
  t.after(() => watcher.close());
  await watcher.start();
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  assert.match(String(await deadline(failure.promise)), /read unavailable/);
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  await delay(100);
  assert.equal(reads, 2);
});
