import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test, {type TestContext} from 'node:test';
import type postgres from 'postgres';
import ts from 'typescript';
import {PUBLICATION_CHANNEL, watchPublication} from '../src/publication-fingerprint.ts';

// Indirect launcher timer flows require implementation review; this helper checks direct intervals.
// Runtime tests below observe actual watcher reads; deadlines and keepalives remain permitted.
/** Identify direct publication-read interval callbacks. */
function directPublicationIntervals(source: string): number {
  const tree = ts.createSourceFile('launcher.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  let matches = 0;
  /** Find direct publication reads inside a timer callback. */
  function readsPublication(node: ts.Node): boolean {
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'readPublication') return true;
    return ts.forEachChild(node, readsPublication) ?? false;
  }
  /** Inspect recurring timer calls without rejecting one-shot timers or references. */
  function visit(node: ts.Node): void {
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'setInterval' &&
        node.arguments[0] && (readsPublication(node.arguments[0]) ||
        (ts.isIdentifier(node.arguments[0]) && node.arguments[0].text === 'readPublication'))) matches++;
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return matches;
}

/** Exercise the former launcher interval without forbidding unrelated timers. */
function verifyLauncherIntervalScope() {
  const source = readFileSync(new URL('../src/launcher.ts', import.meta.url), 'utf8');
  assert.equal(directPublicationIntervals(source), 0, 'launcher must not schedule recurring publication reads');
  assert.equal(directPublicationIntervals('setTimeout(() => readPublication(name, upstream), 1000);'), 0);
  assert.equal(directPublicationIntervals('const timer = setInterval; setInterval(() => keepalive(), 60000);'), 0);
  assert.equal(directPublicationIntervals('setInterval(() => readPublication(name, upstream), 60000);'), 1);
  assert.equal(directPublicationIntervals('setInterval(readPublication, 60000);'), 1);
}
test('launcher has no recurring direct publication-read interval', verifyLauncherIntervalScope);

/** Verify idle simulated minutes and one notification through the actual watcher. */
async function verifyWatcherTimerScope(t: TestContext) {
  t.mock.timers.enable({apis: ['setTimeout', 'setInterval']});
  let reads = 0;
  let generation = '0';
  let notices: ((payload: string) => void) | undefined;
  let changes = 0;
  let closed = false;
  /** Return a publication snapshot through the tagged-query interface. */
  async function query(_strings: TemplateStringsArray, ..._values: unknown[]) {
    reads++;
    return [{generation, tablename: 'tasks', attnames: ['task_id']}];
  }
  /** Register the listener before the first snapshot. */
  async function listen(channel: string, notify: (payload: string) => void, connected: () => void) {
    assert.equal(channel, PUBLICATION_CHANNEL);
    notices = notify;
    connected();
  }
  /** Record watcher connection shutdown. */
  async function end() {closed = true;}
  const sql = Object.assign(query, {listen, end}) as unknown as postgres.Sql;
  /** Count the one changed publication callback. */
  function changed() {changes++;}
  /** Fail if the fake watcher reports a read error. */
  function failed(error: unknown) {throw error;}
  const watcher = watchPublication('ge_zero_display', sql, changed, failed);
  try {
    await watcher.start();
    assert.equal(reads, 1);
    t.mock.timers.tick(180_000);
    await Promise.resolve();
    assert.equal(reads, 1, 'quiet simulated time must not reread publication');
    assert.ok(notices);
    notices('another_publication');
    await Promise.resolve();
    assert.equal(reads, 1);
    generation = '1';
    notices('ge_zero_display');
    await new Promise<void>(/** Wait for the triggered snapshot to drain. */ resolve => setImmediate(/** Complete the drain barrier. */ () => resolve()));
    assert.equal(reads, 2);
    assert.equal(changes, 1);
  } finally {await watcher.close();}
  assert.equal(closed, true);
}
test('watcher reads on notifications, not while simulated time advances', verifyWatcherTimerScope);
