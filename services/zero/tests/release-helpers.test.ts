import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import test from 'node:test';
import {hookTimeoutMs, spawnScript, waitStdoutHook} from './release-helpers.ts';

test('waitStdoutHook rejects when the child exits before the marker', {timeout: hookTimeoutMs},
  /** Verify the hook follows child close and does not wait on a clock. */
  async () => {
    const proc = spawn('bash', ['-c', 'exit 3']);
    await assert.rejects(() => waitStdoutHook(proc, 'NEVER_EMITTED'), /process exited \(3\) before NEVER_EMITTED/);
  });

test('waitStdoutHook detaches stream and close listeners after settling', {timeout: hookTimeoutMs},
  /** Verify waitStdoutHook removes stdout, stderr, and close listeners on resolve and on child exit. */
  async () => {
    const resolved = spawn('bash', ['-c', 'echo READY']);
    await waitStdoutHook(resolved, 'READY');
    assert.equal(resolved.stdout?.listenerCount('data'), 0);
    assert.equal(resolved.stderr?.listenerCount('data'), 0);
    assert.equal(resolved.listenerCount('close'), 0);

    const closed = spawn('bash', ['-c', 'exit 4']);
    await assert.rejects(() => waitStdoutHook(closed, 'NEVER_EMITTED'), /process exited \(4\) before NEVER_EMITTED/);
    assert.equal(closed.stdout?.listenerCount('data'), 0);
    assert.equal(closed.stderr?.listenerCount('data'), 0);
    assert.equal(closed.listenerCount('close'), 0);
  });

test('spawnScript kills a script that outlives its deadline', {timeout: hookTimeoutMs},
  /** Verify a hung release script fails its test instead of blocking node and outliving it as an orphan. */
  () => {
    const res = spawnScript(['-c', 'sleep 2'], process.env, {timeoutMs: 200});
    assert.equal(res.signal, 'SIGKILL');
    assert.equal((res.error as NodeJS.ErrnoException | undefined)?.code, 'ETIMEDOUT');
  });
