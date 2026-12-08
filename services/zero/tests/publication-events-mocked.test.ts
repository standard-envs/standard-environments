import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
import {PUBLICATION_CHANNEL, watchPublication} from '../src/publication-fingerprint.ts';

type Row = {generation: string; tablename: string; attnames: string[]};
type Deferred<T> = {promise: Promise<T>; resolve(value: T): void; reject(error: Error): void};

/** Return an event the test can settle without a timer. */
function event<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>(/** Capture the event's completion functions. */ (yes, no) => {resolve = yes; reject = no;});
  return {promise, resolve, reject};
}

/** Supply the snapshot shape returned by the real query. */
function rows(generation: string): Row[] {
  return [{generation, tablename: 'tasks', attnames: ['task_id']}];
}

/** Drive a real watcher through a fake LISTEN connection and held snapshot reads. */
function connection() {
  const calls: string[] = [];
  const reads: Deferred<Row[]>[] = [];
  let notify!: (payload: string) => void;
  let connected!: () => void;
  /** Start a held query and announce it to the test. */
  function query(_template: TemplateStringsArray, ...values: unknown[]) {
    assert.deepEqual(values, ['ge_zero_display']);
    calls.push(`read:${reads.length + 1}`);
    const result = event<Row[]>();
    reads.push(result);
    return result.promise;
  }
  /** Capture listener callbacks and signal the initial subscription. */
  async function listen(channel: string, onNotice: (payload: string) => void, onConnected: () => void) {
    assert.equal(channel, PUBLICATION_CHANNEL);
    calls.push('listen');
    notify = onNotice;
    connected = onConnected;
    onConnected();
  }
  /** Record closing the fake driver. */
  async function end(options: {timeout: number}) {calls.push(`end:${options.timeout}`);}
  /** Wait for the nth query to begin, without checking it repeatedly. */
  async function readStarted(index: number): Promise<void> {
    await turn();
    assert.equal(reads.length, index, `expected ${index} snapshot reads`);
  }
  /** Deliver one payload on the already registered listener. */
  function notice(payload: string) {notify(payload);}
  /** Signal that the driver has re-established LISTEN. */
  function reconnect() {connected();}
  return {sql: Object.assign(query, {listen, end}) as unknown as postgres.Sql, calls, reads, readStarted, notice, reconnect};
}

/** Yield once to let already-delivered promise callbacks run. */
async function turn(): Promise<void> {
  await new Promise<void>(/** Schedule an event-loop turn without a timer. */ resolve => setImmediate(resolve));
}

for (const wake of ['notice', 'reconnect'] as const) {
  test(`startup drains a ${wake} received during the first read`, /** Select the final committed state before starting. */ async () => {
    const fake = connection();
    let changes = 0;
    /** Record any premature restart request. */
    function changed() {changes++;}
    /** Surface an unexpected watcher failure. */
    function failed(error: unknown) {throw error;}
    const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
    const starting = watcher.start();
    await fake.readStarted(1);
    assert.deepEqual(fake.calls, ['listen', 'read:1']);
    if (wake === 'notice') fake.notice('ge_zero_display');
    else fake.reconnect();
    assert.equal(fake.reads.length, 1, 'a wake cannot overlap the active read');
    fake.reads[0].resolve(rows('0'));
    await fake.readStarted(2);
    assert.equal(changes, 0);
    fake.reads[1].resolve(rows('2'));
    assert.match(await starting, /:2$/);
    assert.equal(changes, 0, 'startup adopts the newest snapshot');
    await watcher.close();
    assert.deepEqual(fake.calls, ['listen', 'read:1', 'read:2', 'end:5']);
  });
}

test('only a matching notice with a changed generation requests restart', /** Ignore other publications and unchanged state. */ async () => {
  const fake = connection();
  let changes = 0;
  /** Record the observed change. */
  function changed() {changes++;}
  /** Surface an unexpected watcher failure. */
  function failed(error: unknown) {throw error;}
  const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
  const starting = watcher.start();
  fake.reads[0].resolve(rows('0'));
  const initial = await starting;
  fake.notice('another_publication');
  await turn();
  assert.equal(fake.reads.length, 1);
  fake.notice('ge_zero_display');
  await fake.readStarted(2);
  fake.reads[1].resolve(rows('0'));
  await turn();
  assert.equal(changes, 0);
  fake.notice('ge_zero_display');
  await fake.readStarted(3);
  fake.reads[2].resolve(rows('2'));
  await turn();
  assert.equal(changes, 1);
  assert.match(initial, /:0$/);
  await watcher.close();
});

test('reconnect rereads durable generation and ignores unchanged state', /** Recover a missed notification without resetting for an unchanged reconnect. */ async () => {
  const fake = connection();
  let changes = 0;
  /** Record the recovered change. */
  function changed() {changes++;}
  /** Surface an unexpected watcher failure. */
  function failed(error: unknown) {throw error;}
  const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
  const starting = watcher.start();
  fake.reads[0].resolve(rows('0'));
  await starting;
  fake.reconnect();
  await fake.readStarted(2);
  fake.reads[1].resolve(rows('0'));
  await turn();
  assert.equal(changes, 0);
  fake.reconnect();
  await fake.readStarted(3);
  fake.reads[2].resolve(rows('2'));
  await turn();
  assert.equal(changes, 1, 'same table shape with newer generation must restart');
  await watcher.close();
});

test('first snapshot failure rejects startup without a restart callback', /** Distinguish startup refusal from a running failure. */ async () => {
  const fake = connection();
  const problem = new Error('initial read failed');
  let failures = 0;
  /** Reject an unexpected change callback. */
  function changed() {assert.fail('failed startup cannot change');}
  /** Count asynchronous failure callbacks. */
  function failed() {failures++;}
  const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
  const starting = watcher.start();
  fake.reads[0].reject(problem);
  await assert.rejects(starting, problem);
  assert.equal(failures, 0);
  await watcher.close();
});

test('later read failure requests one restart and suppresses later wakes', /** A failed active watcher stops reading. */ async () => {
  const fake = connection();
  let observed: unknown;
  const problem = new Error('read failed');
  let failures = 0;
  /** Reject an unexpected change callback. */
  function changed() {assert.fail('failed read cannot change');}
  /** Report the failure to the launcher. */
  function failed(error: unknown) {failures++; observed = error;}
  const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
  const starting = watcher.start();
  fake.reads[0].resolve(rows('0'));
  await starting;
  fake.notice('ge_zero_display');
  await fake.readStarted(2);
  fake.reads[1].reject(problem);
  await turn();
  assert.equal(observed, problem);
  fake.notice('ge_zero_display');
  fake.reconnect();
  await turn();
  assert.equal(fake.reads.length, 2);
  assert.equal(failures, 1);
  await watcher.close();
});

test('closing during a read suppresses its result and later wakes', /** A closed watcher cannot ask the launcher to restart. */ async () => {
  const fake = connection();
  let changes = 0;
  let failures = 0;
  /** Record a callback that must not occur. */
  function changed() {changes++;}
  /** Record a failure that must not occur. */
  function failed() {failures++;}
  const watcher = watchPublication('ge_zero_display', fake.sql, changed, failed);
  const starting = watcher.start();
  fake.reads[0].resolve(rows('0'));
  await starting;
  fake.notice('ge_zero_display');
  await fake.readStarted(2);
  await watcher.close();
  fake.reads[1].resolve(rows('1'));
  fake.notice('ge_zero_display');
  fake.reconnect();
  await turn();
  assert.equal(changes, 0);
  assert.equal(failures, 0);
  assert.equal(fake.reads.length, 2);
  assert.equal(fake.calls.at(-1), 'end:5');
});
