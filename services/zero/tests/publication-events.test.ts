import assert from 'node:assert/strict';
import {setTimeout as delay} from 'node:timers/promises';
import test, {type TestContext} from 'node:test';
import postgres from 'postgres';
import {fingerprint, PUBLICATION_CHANNEL, readPublication, watchPublication} from '../src/publication-fingerprint.ts';

/** Expose a single event's completion without a polling wait. */
function event<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>(/** Capture event resolution and rejection. */ (yes, no) => { resolve = yes; reject = no; });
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
  const admin = postgres(url, {max: 1, onnotice: /** Ignore fixture database notices. */ () => {}});
  const sql = postgres(url, {max: 1, onnotice: /** Ignore listener database notices. */ () => {}, connection: {application_name: name}});
  t.after(/** Drop only the publication and table owned by this fixture. */ async () => {
    await sql.end({timeout: 1});
    await admin.unsafe(`DROP PUBLICATION IF EXISTS ${name}`);
    await admin.unsafe(`DROP TABLE IF EXISTS ${table}`);
    await admin`DELETE FROM public.zero_publication_revisions WHERE name = ${name}`;
    await admin.end({timeout: 1});
  });
  await admin`CREATE TABLE IF NOT EXISTS public.zero_publication_revisions (name text PRIMARY KEY, generation bigint NOT NULL)`;
  await admin`INSERT INTO public.zero_publication_revisions VALUES (${name}, 0)`;
  await admin.unsafe(`CREATE TABLE ${table} (a int primary key, b int)`);
  await admin.unsafe(`CREATE PUBLICATION ${name} FOR TABLE ${table} (a)`);
  return {url, name, table, admin, sql};
}

/** Fail a missing event at a bounded deadline without polling application state. */
async function deadline<T>(promise: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const timeout = new Promise<never>(/** Reject if the awaited event misses its deadline. */ (_resolve, reject) => {
    timer = setTimeout(/** Fail the event wait at the deadline. */ () => reject(new Error('publication event deadline')), 3000);
  });
  try { return await Promise.race([promise, timeout]); }
  finally { clearTimeout(timer!); }
}

test('LISTEN precedes the initial snapshot; unchanged commits, rollback and idle do not restart', /** Verify subscription order and committed wake behavior. */ async t => {
  const f = await fixture(t);
  if (!f) return;
  const queries: string[] = [];
  const sql = postgres(f.url, {max: 1, debug: /** Record queries issued by the listener. */ (_id, query) => { queries.push(query); }});
  const changed = event<void>();
  const watcher = watchPublication(f.name, sql, changed.resolve, changed.reject);
  t.after(/** Close the publication watcher. */ () => watcher.close());
  const initial = await watcher.start();
  assert.equal(initial, `${fingerprint(await readPublication(f.name, {url: f.url}))}:0`);
  assert.ok(queries.findIndex(/** Find the LISTEN query. */ q => q.startsWith('listen ')) < queries.findIndex(/** Find the initial publication query. */ q => q.includes('pg_publication_tables')));
  const startupReads = queries.filter(/** Count initial publication reads. */ q => q.includes('pg_publication_tables')).length;
  await delay(350);
  assert.equal(queries.filter(/** Count publication reads after the quiet window. */ q => q.includes('pg_publication_tables')).length, startupReads);
  await f.admin.notify(PUBLICATION_CHANNEL, 'another_publication');
  await delay(50);
  assert.equal(queries.filter(/** Count publication reads after an unrelated wake. */ q => q.includes('pg_publication_tables')).length, startupReads);
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  await sql`SELECT 1`;
  await assert.rejects(f.admin.begin(/** Roll back a publication change and its wake. */ async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    throw new Error('rollback');
  }), /rollback/);
  let restarted = false;
  void changed.promise.then(/** Record a restart request. */ () => { restarted = true; });
  await delay(50);
  assert.equal(restarted, false);
  await f.admin.begin(/** Commit the publication change and its wake. */ async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    await delay(50);
    assert.equal(restarted, false, 'uncommitted publication DDL cannot wake the watcher');
  });
  await deadline(changed.promise);
});

/** Coalesced changes and an offline round trip must both change the replica marker. */
async function verifyRoundTripHistory(t: TestContext) {
  const found = await fixture(t);
  if (!found) return;
  const f = found;
  const blocked = event<void>();
  const release = event<void>();
  const changed = event<void>();
  let reads = 0;
  const sql = new Proxy(f.sql, {
    /** Delay the first event snapshot until both commits are durable. */
    apply(target, receiver, args) {
      if (!String(args[0]).includes('pg_publication_tables') || ++reads !== 2) return Reflect.apply(target, receiver, args);
      blocked.resolve();
      return release.promise.then(/** Run the held publication read after release. */ () => Reflect.apply(target, receiver, args));
    },
  });
  const watcher = watchPublication(f.name, sql, changed.resolve, changed.reject);
  const initial = await watcher.start();
  /** Commit a publication shape and advance the revision in the same transaction. */
  async function change(columns: string, notify = true): Promise<void> {
    await f.admin.begin(/** Commit a publication shape and generation. */ async tx => {
      await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (${columns})`);
      await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
      if (notify) await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    });
  }
  await change('a, b');
  await deadline(blocked.promise);
  await change('a');
  release.resolve();
  await deadline(changed.promise);
  await watcher.close();
  const reconnectName = `${f.name}_reconnect`;
  const restartSql = postgres(f.url, {max: 1, connection: {application_name: reconnectName}});
  const reconnected = event<void>();
  const restart = watchPublication(f.name, restartSql, reconnected.resolve, reconnected.reject);
  t.after(/** Close the reconnect watcher. */ () => restart.close());
  const after = await restart.start();
  assert.equal(initial.split(':')[0], after.split(':')[0]);
  assert.notEqual(initial, after, 'the same table set must retain the committed history');
  await change('a, b', false);
  await change('a', false);
  const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${reconnectName} AND query LIKE 'listen %'`;
  assert.equal(listeners.length, 1);
  await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
  await deadline(reconnected.promise);
  await restart.close();
  await change('a, b');
  await change('a');
  const offlineSql = postgres(f.url, {max: 1});
  const offline = watchPublication(f.name, offlineSql, /** Ignore unexpected offline change callbacks. */ () => {}, /** Propagate offline watcher errors. */ error => {throw error;});
  t.after(/** Close the offline watcher. */ () => offline.close());
  const afterOffline = await offline.start();
  assert.equal(after.split(':')[0], afterOffline.split(':')[0]);
  assert.equal(afterOffline, `${after.split(':')[0]}:6`, 'offline commits must advance the marker');
}
test('publication round trips remain visible through coalescing and offline periods', verifyRoundTripHistory);

/** Refuse startup when a publication has no durable revision. */
async function verifyMissingGeneration(t: TestContext) {
  const f = await fixture(t);
  if (!f) return;
  await f.admin`DELETE FROM public.zero_publication_revisions WHERE name = ${f.name}`;
  const watcher = watchPublication(f.name, f.sql, /** Reject a change without durable state. */ () => assert.fail('missing state cannot change'), /** Reject an asynchronous startup failure callback. */ () => assert.fail('startup error must reject'));
  t.after(/** Close the missing-generation watcher. */ () => watcher.close());
  await assert.rejects(watcher.start(), /missing publication generation/);
}
test('missing durable generation refuses startup', verifyMissingGeneration);

/** Reconnection with the same durable marker must leave the replica running. */
async function verifyStableReconnect(t: TestContext) {
  const f = await fixture(t);
  if (!f) return;
  const reread = event<void>();
  let reads = 0;
  let changes = 0;
  const sql = new Proxy(f.sql, {
    /** Observe the completed reconnect snapshot. */
    apply(target, receiver, args) {
      const query = Reflect.apply(target, receiver, args);
      if (!String(args[0]).includes('pg_publication_tables') || ++reads !== 2) return query;
      return query.then(/** Signal completion of the reconnect snapshot. */ (rows: unknown) => {reread.resolve(); return rows;});
    },
  });
  /** Count restarts requested by the watcher. */
  function changed(): void {changes++;}
  const watcher = watchPublication(f.name, sql, changed, /** Propagate reconnect watcher errors. */ error => {throw error;});
  t.after(/** Close the reconnect watcher. */ () => watcher.close());
  await watcher.start();
  const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${f.name} AND query LIKE 'listen %'`;
  assert.equal(listeners.length, 1);
  await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
  await deadline(reread.promise);
  await delay(50);
  assert.equal(changes, 0);
}
test('an unchanged reconnect keeps the running replica', verifyStableReconnect);

for (const wake of ['notification', 'reconnect']) {
  test(`a ${wake} during the first snapshot is drained before startup returns`, /** Verify a startup wake is drained before return. */ async t => {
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
        return /** Wrap listener events for the startup barrier. */ (channel: string, callback: (value: string) => void, onlisten: () => void) => target.listen(channel, /** Forward a delivered notification and signal the barrier. */ value => {
          callback(value);
          notified.resolve();
        }, /** Forward listener readiness and detect reconnect. */ () => { onlisten(); if (++subscriptions > 1) notified.resolve(); });
      },
      /** Hold the first actual database result while its commit notification arrives. */
      apply(target, receiver, args) {
        const query = Reflect.apply(target, receiver, args);
        if (!String(args[0]).includes('pg_publication_tables') || ++reads !== 1) return query;
        return query.then(/** Hold the first database snapshot until released. */ async (rows: unknown) => { snapshot.resolve(); await release.promise; return rows; });
      },
    });
    const watcher = watchPublication(f.name, sql, /** Reject a premature startup change. */ () => assert.fail('startup must choose the latest fingerprint'), /** Propagate startup watcher errors. */ error => { throw error; });
    t.after(/** Close the startup watcher. */ () => watcher.close());
    const starting = watcher.start();
    await deadline(snapshot.promise);
    await f.admin.begin(/** Commit a change during the first snapshot. */ async tx => {
      await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
      await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
      if (wake === 'notification') await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
    });
    if (wake === 'reconnect') {
      const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${f.name} AND query LIKE 'listen %'`;
      assert.equal(listeners.length, 1);
      await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
    }
    await deadline(notified.promise);
    release.resolve();
    assert.equal(await starting, `${fingerprint(await readPublication(f.name, {url: f.url}))}:1`);
    assert.equal(reads, 2);
  });
}

test('reconnect fingerprints durable DDL without a delivered notification', /** Verify reconnect recovers a missed notification. */ async t => {
  const f = await fixture(t);
  if (!f) return;
  const changed = event<void>();
  const watcher = watchPublication(f.name, f.sql, changed.resolve, changed.reject);
  t.after(/** Close the reconnect watcher. */ () => watcher.close());
  await watcher.start();
  await f.admin.begin(/** Commit publication DDL without a notification. */ async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
  });
  const listeners = await f.admin<{pid: number}[]>`SELECT pid FROM pg_stat_activity WHERE application_name = ${f.name} AND query LIKE 'listen %'`;
  assert.equal(listeners.length, 1);
  // No NOTIFY: terminating the listener forces a reconnect to recover durable state.
  await f.admin`SELECT pg_terminate_backend(${listeners[0].pid})`;
  await deadline(changed.promise);
});

test('startup fingerprints a publication change committed before subscription', /** Verify startup sees a change committed before subscription. */ async t => {
  const f = await fixture(t);
  if (!f) return;
  await f.admin.begin(/** Commit the publication change before startup. */ async tx => {
    await tx.unsafe(`ALTER PUBLICATION ${f.name} SET TABLE ${f.table} (a, b)`);
    await tx`UPDATE public.zero_publication_revisions SET generation = generation + 1 WHERE name = ${f.name}`;
    await tx`SELECT pg_notify(${PUBLICATION_CHANNEL}, ${f.name})`;
  });
  const watcher = watchPublication(f.name, f.sql, /** Reject a startup change callback. */ () => assert.fail('startup must adopt committed state'), /** Propagate watcher errors. */ error => { throw error; });
  t.after(/** Close the startup watcher. */ () => watcher.close());
  assert.equal(await watcher.start(), `${fingerprint(await readPublication(f.name, {url: f.url}))}:1`);
});

test('a failed first snapshot rejects startup without invoking the failure callback', /** Verify a failed first snapshot rejects startup. */ async t => {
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
  const watcher = watchPublication(f.name, sql, /** Reject a change after a failed snapshot. */ () => assert.fail('a failed snapshot cannot establish a change'), /** Count asynchronous failure callbacks. */ () => { failures++; });
  t.after(/** Close the failed-start watcher. */ () => watcher.close());
  await assert.rejects(watcher.start(), /** Match the original startup error. */ received => received === error);
  assert.equal(reads, 1);
  assert.equal(failures, 0);
});

test('a failed event read invokes the restart path once and issues no quiet retries', /** Verify a later snapshot failure requests one restart. */ async t => {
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
  const watcher = watchPublication(f.name, sql, /** Reject a change after a failed read. */ () => assert.fail('failed reads cannot establish a change'), failure.resolve);
  t.after(/** Close the failed-read watcher. */ () => watcher.close());
  await watcher.start();
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  assert.match(String(await deadline(failure.promise)), /read unavailable/);
  await f.admin.notify(PUBLICATION_CHANNEL, f.name);
  await delay(100);
  assert.equal(reads, 2);
});
