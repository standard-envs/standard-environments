import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {runInNewContext} from 'node:vm';
import test from 'node:test';
import ts from 'typescript';
import {epochEnvironment} from '../src/config.ts';
import {createStopper, startReconciled} from '../src/publication-lifecycle.ts';

const launcher = new URL('../src/launcher.ts', import.meta.url);

/** Find the launcher's actual lifecycle call without running its entrypoint. */
function callSource(name: string): string {
  const source = readFileSync(launcher, 'utf8');
  const tree = ts.createSourceFile('launcher.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  let found: ts.CallExpression | undefined;
  /** Find a direct call to the lifecycle function. */
  function visit(node: ts.Node): void {
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === name) found = node;
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.ok(found, `launcher must call ${name}`);
  if (name === 'startReconciled') assert.ok(ts.isAwaitExpression(found.parent), 'launcher must await startup');
  return found.getText(tree).replaceAll('import.meta.url', JSON.stringify(launcher.href));
}

/** Evaluate the actual call with only the launcher's external values replaced. */
function evaluate(source: string, context: Record<string, unknown>): Record<string, unknown> {
  const code = ts.transpileModule(source, {compilerOptions: {target: ts.ScriptTarget.ES2022}}).outputText;
  runInNewContext(code, context);
  return context;
}

test('launcher connects the real stopper to its cleanup boundaries', /** Exercise the actual createStopper call from the launcher. */ async () => {
  const trace: string[] = [];
  const context = {
    createStopper,
    proxy: {/** Mark the proxy. */ shuttingDown() {trace.push('proxy-shutdown');}, /** Close the proxy. */ close() {trace.push('proxy-close');}},
    publication: {/** Close the publication listener. */ async close() {trace.push('listener-close');}},
    connector: {/** Close the connector. */ close() {trace.push('connector-close');}},
    children: ['first', 'second'], operatorDirectory: '/operator',
    /** Stop the launcher children. */
    async stopChildren(children: string[]) {trace.push(`children:${children.length}`);},
    /** Remove the launcher's operator directory. */
    async rm(directory: string, options: {recursive: boolean; force: boolean}) {trace.push(`remove:${directory}:${options.recursive}:${options.force}`);},
    process: {/** Record the process exit code. */ set exitCode(code: number) {trace.push(`exit:${code}`);}},
  };
  const scope = evaluate(`const {stop} = ${callSource('createStopper')}; globalThis.stop = stop;`, context);
  await (scope.stop as (code: number) => Promise<void>)(1);
  assert.deepEqual(trace, ['proxy-shutdown', 'listener-close', 'children:2', 'proxy-close', 'connector-close', 'remove:/operator:true:true', 'exit:1']);
});

test('launcher reconciles the selected marker before starting either child', /** Exercise the actual startReconciled call from the launcher. */ async () => {
  let release!: (result: 'reset') => void;
  const pending = new Promise<'reset'>(/** Hold reconciliation until the test releases it. */ done => {release = done;});
  const trace: string[] = [];
  const env: NodeJS.ProcessEnv = {};
  const context = {
    startReconciled, epochEnvironment, dirname, join, fileURLToPath, URL,
    replicaFile: '/data/replica.db', published: 'hash:2', children: [], env, process: {execPath: 'node'},
    /** The launcher has not started stopping. */
    isStopping() {return false;},
    /** Record the launcher's actual arguments. */
    reconcileReplica(replica: string, marker: string) {trace.push(`reconcile:${replica}:${marker}:${env.ZERO_UPSTREAM_PG_REPLICATION_EPOCH}`); return pending;},
    /** Record each child without starting a process. */
    spawn(_command: string, _args: string[], options: {env: NodeJS.ProcessEnv}) {trace.push(`spawn:${options.env.ZERO_UPSTREAM_PG_REPLICATION_EPOCH}`); return {/** Capture no process events. */ on() {}};},
    /** Supply the stop callback used by child handlers. */
    stop() {trace.push('stop');},
    console: {/** Record the reset report. */ log() {trace.push('reset-reported');}},
  };
  const scope = evaluate(`globalThis.running = ${callSource('startReconciled')};`, context);
  assert.deepEqual(trace, ['reconcile:/data/replica.db:hash:2:2']);
  release('reset');
  await scope.running;
  assert.deepEqual(trace, ['reconcile:/data/replica.db:hash:2:2', 'reset-reported', 'spawn:2', 'spawn:2']);
});

test('launcher maps publication and signal events to the existing exit codes', /** Exercise the launcher's own event callbacks. */ () => {
  const tree = ts.createSourceFile('launcher.ts', readFileSync(launcher, 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  const calls: string[] = [];
  /** Find watcher creation and both signal registrations. */
  function visit(node: ts.Node): void {
    if (ts.isCallExpression(node) && ['watchPublication', 'process.on'].includes(node.expression.getText(tree))) calls.push(node.getText(tree));
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.equal(calls.length, 3);
  const exits: number[] = [];
  let changed!: () => void;
  let failed!: (error: Error) => void;
  const signals = new Map<string, () => void>();
  const context = {
    PUBLICATION_NAME: 'ge_zero_display', upstream: {},
    /** Give the watcher its fake upstream connection. */
    publicationConnection() {return {};},
    /** Capture the actual callbacks supplied by the launcher. */
    watchPublication(_name: string, _sql: unknown, onChange: () => void, onFailure: (error: Error) => void) {changed = onChange; failed = onFailure;},
    /** Record the requested process exit code. */
    stop(code: number) {exits.push(code);},
    console: {/** Ignore the change report. */ log() {}, /** Ignore the failure report. */ error() {}},
    process: {/** Capture the launcher's signal handler. */ on(name: string, handler: () => void) {signals.set(name, handler);}},
  };
  for (const call of calls) evaluate(`${call};`, context);
  changed();
  failed(new Error('read failed'));
  assert.deepEqual([...signals.keys()], ['SIGTERM', 'SIGINT']);
  signals.get('SIGTERM')!();
  signals.get('SIGINT')!();
  assert.deepEqual(exits, [1, 1, 0, 0]);
});
