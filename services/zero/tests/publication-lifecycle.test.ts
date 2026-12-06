import assert from 'node:assert/strict';
import test from 'node:test';
import {createStopper, planReplica, startReconciled, type StopOperations} from '../src/publication-lifecycle.ts';
import {reconcileReplica} from '../src/publication-fingerprint.ts';

type Deferred<T> = {promise: Promise<T>; resolve(value: T): void};
/** Return a manually settled event without starting a timer. */
function event<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(/** Capture the event completion. */ done => {resolve = done;});
  return {promise, resolve};
}

/** Let already-delivered async callbacks finish one event-loop turn. */
async function turn(): Promise<void> {
  await new Promise<void>(/** Schedule one turn without a timer. */ resolve => setImmediate(resolve));
}

/** Run a stop against recorded boundaries and optionally hold child shutdown. */
function stopFixture(withProxy = true, rejectListener = false) {
  const trace: string[] = [];
  const children = event<void>();
  const ops: StopOperations = {
    /** Mark the optional proxy before shutting down the listener. */
    proxyShutdown() {if (withProxy) trace.push('proxy-shutdown');},
    /** Close or fail the publication listener. */
    async closePublication() {trace.push('listener-close'); if (rejectListener) throw Error('listener-failed');},
    /** Hold both child exits until the test releases them. */
    async stopChildren() {trace.push('children-stop:2'); await children.promise; trace.push('children-stopped');},
    /** Close the optional proxy. */
    closeProxy() {if (withProxy) trace.push('proxy-close');},
    /** Close the connector. */
    closeConnector() {trace.push('connector-close');},
    /** Record deletion of the operator directory. */
    async removeOperator() {trace.push('remove:/operator:true:true');},
    /** Record the exact exit code selected by the caller. */
    setExitCode(code: number) {trace.push(`exit:${code}`);},
  };
  return {trace, children, stopper: createStopper(ops)};
}

for (const [name, code] of [['change', 1], ['failure', 1], ['signal', 0]] as const) {
  test(`${name} preserves stop ordering and exit code`, /** Match the pre-extraction shutdown trace. */ async () => {
    const {trace, children, stopper} = stopFixture();
    const stopping = stopper.stop(code);
    assert.deepEqual(trace, ['proxy-shutdown', 'listener-close']);
    await turn();
    assert.deepEqual(trace, ['proxy-shutdown', 'listener-close', 'children-stop:2']);
    children.resolve();
    await stopping;
    assert.deepEqual(trace, ['proxy-shutdown', 'listener-close', 'children-stop:2', 'children-stopped', 'proxy-close', 'connector-close', 'remove:/operator:true:true', `exit:${code}`]);
    assert.equal(stopper.isStopping(), true);
  });
}

test('a stop without a proxy keeps the remaining order', /** Preserve the local-upstream path. */ async () => {
  const {trace, children, stopper} = stopFixture(false);
  const stopping = stopper.stop(0);
  assert.deepEqual(trace, ['listener-close']);
  await turn();
  assert.deepEqual(trace, ['listener-close', 'children-stop:2']);
  children.resolve();
  await stopping;
  assert.deepEqual(trace, ['listener-close', 'children-stop:2', 'children-stopped', 'connector-close', 'remove:/operator:true:true', 'exit:0']);
});

test('a duplicate in-flight stop does not repeat cleanup', /** Preserve the original idempotency guard. */ async () => {
  const {trace, children, stopper} = stopFixture();
  const first = stopper.stop(1);
  await turn();
  const duplicate = stopper.stop(0);
  await turn();
  assert.deepEqual(trace, ['proxy-shutdown', 'listener-close', 'children-stop:2']);
  children.resolve();
  await Promise.all([first, duplicate]);
  assert.deepEqual(trace, ['proxy-shutdown', 'listener-close', 'children-stop:2', 'children-stopped', 'proxy-close', 'connector-close', 'remove:/operator:true:true', 'exit:1']);
});

test('listener rejection stops the sequence and stays rejected', /** Preserve the original rejection behavior. */ async () => {
  const {trace, stopper} = stopFixture(true, true);
  let outcome = 'pending';
  const stopped = stopper.stop(1).then(/** Record an unexpected success. */ () => {outcome = 'resolved';},
    /** Record the listener failure. */ (error: Error) => {outcome = error.message;});
  await turn();
  assert.equal(outcome, 'listener-failed');
  await stopped;
  assert.deepEqual(trace, ['proxy-shutdown', 'listener-close']);
  assert.equal(stopper.isStopping(), true);
});

test('matching replica marker plans no reset', /** An unchanged publication keeps the replica. */ () => {
  assert.equal(planReplica('/data/replica.db', 'hash:7', 'hash:7'), undefined);
});

for (const recorded of [undefined, 'old:1'] as const) {
  test(`different marker ${recorded ?? 'missing'} plans the exact reset`, /** Specify all paths and marker bytes independently. */ () => {
    assert.deepEqual(planReplica('/data/replica.db', recorded, 'new:2'), {
      remove: ['/data/replica.db', '/data/replica.db-wal', '/data/replica.db-shm'],
      directory: '/data', marker: '/data/published.fingerprint', contents: 'new:2\n',
    });
  });
}

test('replica reset waits for all removals before the marker write', /** Preserve parallel deletes and write order. */ async () => {
  const plan = planReplica('/data/replica.db', 'old:1', 'new:2');
  assert.ok(plan);
  const released = event<void>();
  const trace: string[] = [];
  const reset = reconcileReplica('/data/replica.db', 'new:2', {
    /** Return the prior marker without reading a file. */
    async read() {return 'old:1';},
    /** Begin each file deletion with the old force option. */
    async remove(path) {trace.push(`remove:${path}`); await released.promise;},
    /** Create the marker directory after deleting files. */
    async mkdir(path) {trace.push(`mkdir:${path}`);},
    /** Write the new durable marker last. */
    async write(path, contents) {trace.push(`write:${path}:${JSON.stringify(contents)}`);},
  });
  await new Promise<void>(/** Wait one event-loop turn for the read continuation. */ resolve => setImmediate(resolve));
  assert.deepEqual(trace, ['remove:/data/replica.db', 'remove:/data/replica.db-wal', 'remove:/data/replica.db-shm']);
  released.resolve();
  assert.equal(await reset, 'reset');
  assert.deepEqual(trace, ['remove:/data/replica.db', 'remove:/data/replica.db-wal', 'remove:/data/replica.db-shm', 'mkdir:/data', 'write:/data/published.fingerprint:"new:2\\n"']);
});

test('startup waits for reconciliation before it spawns', /** Hold the real marker write while ensuring no child starts. */ async () => {
  const release = event<void>();
  const trace: string[] = [];
  /** The launcher has not begun stopping. */
  function isStopping() {return false;}
  /** Exercise the actual reconciliation with mocked file operations. */
  function reconcile() {return reconcileReplica('/data/replica.db', 'new:2', {
    /** Return the old publication marker. */
    async read() {return 'old:1';},
    /** Remove one file without touching disk. */
    async remove() {},
    /** Create no actual directory. */
    async mkdir() {},
    /** Hold the marker write until the test releases it. */
    async write() {trace.push('write-start'); await release.promise; trace.push('marker-written');},
  });}
  /** Record that reconciliation reported its result. */
  function reconciled(result: 'kept' | 'reset') {trace.push(`result:${result}`);}
  /** Record the first child spawn. */
  function spawn() {trace.push('spawn');}
  const starting = startReconciled(isStopping, reconcile, reconciled, spawn);
  await turn();
  assert.deepEqual(trace, ['write-start']);
  release.resolve();
  await starting;
  assert.deepEqual(trace, ['write-start', 'marker-written', 'result:reset', 'spawn']);
});

test('a stop before reconciliation prevents both reconciliation and spawn', /** Preserve the first startup stop check. */ async () => {
  const trace: string[] = [];
  /** Shutdown is already in progress. */
  function isStopping() {return true;}
  /** Record an unexpected reconciliation. */
  async function reconcile() {trace.push('reconcile');}
  /** Record an unexpected spawn. */
  function spawn() {trace.push('spawn');}
  /** The launcher reports a reset without changing this trace. */
  function reconciled() {}
  await startReconciled(isStopping, reconcile, reconciled, spawn);
  assert.deepEqual(trace, []);
});

test('a stop during reconciliation prevents spawn', /** Preserve the second startup stop check. */ async () => {
  const release = event<void>();
  const trace: string[] = [];
  let stopping = false;
  /** Read the current stop state. */
  function isStopping() {return stopping;}
  /** Hold reconciliation while shutdown starts. */
  async function reconcile() {trace.push('reconcile'); await release.promise; trace.push('marker-written');}
  /** Record an unexpected spawn. */
  function spawn() {trace.push('spawn');}
  /** The launcher still reports the completed reconciliation during shutdown. */
  function reconciled() {trace.push('report');}
  const starting = startReconciled(isStopping, reconcile, reconciled, spawn);
  stopping = true;
  release.resolve();
  await starting;
  assert.deepEqual(trace, ['reconcile', 'marker-written', 'report']);
});

test('a matching saved marker keeps all replica files', /** The production caller trims the existing marker before deciding. */ async () => {
  const writes: string[] = [];
  const result = await reconcileReplica('/data/replica.db', 'hash:7', {
    /** Return the existing marker with its trailing newline. */
    async read() {return 'hash:7\n';},
    /** Record an unexpected removal. */
    async remove(path) {writes.push(`remove:${path}`);},
    /** Record an unexpected directory write. */
    async mkdir(path) {writes.push(`mkdir:${path}`);},
    /** Record an unexpected marker write. */
    async write(path) {writes.push(`write:${path}`);},
  });
  assert.equal(result, 'kept');
  assert.deepEqual(writes, []);
});

test('an unreadable marker resets the replica', /** Preserve the existing read-error fallback. */ async () => {
  const writes: string[] = [];
  const result = await reconcileReplica('/data/replica.db', 'hash:7', {
    /** Simulate a marker read error. */
    async read() {throw Error('unreadable');},
    /** Record each stale replica removal. */
    async remove(path) {writes.push(`remove:${path}`);},
    /** Record directory creation. */
    async mkdir(path) {writes.push(`mkdir:${path}`);},
    /** Record the replacement marker. */
    async write(path, contents) {writes.push(`write:${path}:${JSON.stringify(contents)}`);},
  });
  assert.equal(result, 'reset');
  assert.deepEqual(writes, ['remove:/data/replica.db', 'remove:/data/replica.db-wal', 'remove:/data/replica.db-shm', 'mkdir:/data', 'write:/data/published.fingerprint:"hash:7\\n"']);
});
