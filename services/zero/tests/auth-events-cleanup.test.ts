import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {mkdir, mkdtemp, open, rm} from 'node:fs/promises';
import {createServer} from 'node:http';
import {homedir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import postgres from 'postgres';
import {cleanup} from '../proof/auth-events-cleanup.ts';
import {stopChildren} from '../src/processes.ts';

/** Verify cleanup continues after resource failures. */
async function verifyCleanup() {
  const cache = join(homedir(), '.cache/ge-zero-events-proof');
  await mkdir(cache, {recursive: true});
  const directory = await mkdtemp(join(cache, 'cleanup-'));
  const log = await open(join(directory, 'cache.log'), 'w');
  const child = spawn(process.execPath, ['-e', 'process.stdin.resume()'], {stdio: 'pipe'});
  await once(child, 'spawn');
  const server = createServer();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const sql = postgres('postgresql://ge:ge@127.0.0.1:5447/ge_test_zero_events');
  const first = new Error('client close failed');
  const second = new Error('another close failed');
  const attempts: string[] = [];
  try {
    let failure: unknown;
    try {
      await cleanup([
        /** Record the first failing client cleanup. */ async () => {attempts.push('client'); throw first;},
        /** Record the peer cleanup. */ () => {attempts.push('peer');},
        /** Stop the fixture child. */ () => stopChildren([child]),
        /** Close active server connections. */ () => server.closeAllConnections(),
        /** Wait for the fixture server to close. */ () => new Promise<void>(/** Resolve when the server closes. */ done => server.close(/** Complete the server-close wait. */ () => done())),
        /** Record the second cleanup failure. */ async () => {attempts.push('other'); throw second;},
        /** Close and record the database cleanup. */ async () => {await sql.end({timeout: 5}); attempts.push('sql');},
        /** Close the fixture log. */ () => log.close(),
      ]);
    } catch (error) {failure = error;}
    assert.deepEqual(attempts, ['client', 'peer', 'other', 'sql']);
    assert.notEqual(child.exitCode ?? child.signalCode, null);
    assert.equal(server.listening, false);
    await assert.rejects(log.stat(), /closed|EBADF/i);
    assert.ok(failure instanceof AggregateError);
    assert.deepEqual(failure.errors, [first, second]);
  } finally {
    await Promise.allSettled([
      stopChildren([child]),
      new Promise<void>(/** Resolve when the fixture server closes. */ done => server.close(/** Complete the server-close wait. */ () => done())),
      sql.end({timeout: 5}),
      log.close(),
    ]);
    await rm(directory, {recursive: true, force: true});
  }
}
test('cleanup attempts every resource and retains multiple close failures', verifyCleanup);
